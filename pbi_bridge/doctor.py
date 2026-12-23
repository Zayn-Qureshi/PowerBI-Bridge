"""Setup checker: is this PC ready for PowerBI-Bridge, and what to fix if not.

Used by the `doctor` tool and by `PowerBI-Bridge.exe --doctor`.
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Optional

from .paths import DATA, LIB_DIR

OK, WARN, FAIL = "ok", "warn", "fail"


def _check(name: str, status: str, detail: str, fix: str = "") -> dict:
    d = {"check": name, "status": status, "detail": detail}
    if fix and status != OK:
        d["fix"] = fix
    return d


def _reg(path: str, value: str) -> Optional[object]:
    try:
        import winreg
        root, sub = path.split("\\", 1)
        hive = {"HKLM": winreg.HKEY_LOCAL_MACHINE, "HKCU": winreg.HKEY_CURRENT_USER}[root]
        with winreg.OpenKey(hive, sub) as k:
            return winreg.QueryValueEx(k, value)[0]
    except OSError:
        return None


def desktop_installs() -> list[dict]:
    """Power BI Desktop installs: the normal (MSI) one and/or the Microsoft Store one."""
    found = []
    for base in (os.environ.get("ProgramFiles", r"C:\Program Files"), os.environ.get("ProgramFiles(x86)", "")):
        exe = Path(base) / "Microsoft Power BI Desktop" / "bin" / "PBIDesktop.exe"
        if base and exe.is_file():
            found.append({"kind": "installer (MSI)", "path": str(exe), "version": _file_version(exe)})
    apps = Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "WindowsApps"
    try:
        for d in apps.glob("Microsoft.MicrosoftPowerBIDesktop_*"):
            found.append({"kind": "Microsoft Store", "path": str(d), "version": d.name.split("_")[1]})
    except OSError:
        if (Path.home() / "Microsoft" / "Power BI Desktop Store App").is_dir():
            found.append({"kind": "Microsoft Store", "path": "(WindowsApps, not readable)", "version": None})
    return found


def _file_version(p: Path) -> Optional[str]:
    try:
        from .proc import run
        r = run(["powershell", "-NoProfile", "-Command", f"(Get-Item '{p}').VersionInfo.ProductVersion"], timeout=15)
        return r.stdout.strip() or None
    except Exception:
        return None


def _tool_version(cmd: str, args: list[str]) -> Optional[str]:
    exe = (shutil.which(cmd + ".cmd") or shutil.which(cmd + ".exe") or shutil.which(cmd)) if os.name == "nt" else shutil.which(cmd)
    if not exe:
        return None
    if cmd == "pbiviz":   # 'pbiviz --version' checks for updates online and can take a long time
        pkg = Path(exe).parent / "node_modules" / "powerbi-visuals-tools" / "package.json"
        try:
            return "powerbi-visuals-tools " + json.loads(pkg.read_text(encoding="utf-8"))["version"]
        except Exception:
            pass
    try:
        from .proc import run
        r = run([exe, *args], timeout=20)
        return (r.stdout or r.stderr).strip().splitlines()[0] if (r.stdout or r.stderr).strip() else "installed"
    except Exception:
        return "installed"


UI_ONLY = ("Model, DAX and .pbip report tools are not affected; only screenshot and click tools are, until "
           "PowerBI-Bridge is updated.")


def _ui_language(instances: list[dict]) -> dict:
    """Desktop's UI language only matters for pressing its buttons (found by label, English or a known translation)."""
    known = {"home", *__import__("pbi_bridge.desktop", fromlist=["LABELS"]).LABELS["home"]}
    if instances and instances[0].get("hwnd"):
        try:
            from pywinauto import Desktop
            win = Desktop(backend="uia").window(handle=instances[0]["hwnd"])
            tabs = {t.window_text().strip().lower() for t in win.descendants(control_type="TabItem")}
            if {"home", "insert", "modeling", "view"} & tabs:
                return _check("Desktop language", OK, "English ribbon")
            if known & tabs:
                return _check("Desktop language", OK, f"translated ribbon ({sorted(known & tabs)[0]}): supported")
            return _check("Desktop language", WARN, f"ribbon language not recognised ({sorted(tabs)[:6]})",
                          "Model, DAX, report-file tools and screenshots work in any language. Pressing Desktop's "
                          "buttons (Refresh, Publish, save prompts) may not: refresh falls back to the model engine. "
                          "For everything: File > Options > Regional settings > Application language = English.")
        except Exception as e:
            return _check("Desktop language", WARN, f"could not read the ribbon ({e})")
    return _check("Desktop language", OK, "checked when a report is open")


def _reload_support(live: list[dict]) -> dict:
    """Can Desktop reload edited report files without closing (Desktop Bridge)?"""
    policy = _reg(r"HKLM\SOFTWARE\Policies\Microsoft\Power BI Desktop", "DesktopNamedPipeBridge")
    if policy == 0:
        return _check("Reload without reopening", WARN, "turned off by your organization (policy DesktopNamedPipeBridge = 0)",
                      "Report edits still work, but Desktop is closed and reopened for them. Ask IT to allow it.")
    if not live:
        return _check("Reload without reopening", OK, "checked when a report is open")
    from . import desktop
    ok = [i["report"] for i in live if desktop.bridge_available(i["pid"])]
    if len(ok) == len(live):
        return _check("Reload without reopening", OK, "available: report edits appear in the open Desktop in a few seconds, without reopening")
    return _check("Reload without reopening", WARN,
                  f"not available for {[i['report'] for i in live if i['report'] not in ok]}",
                  "Report edits still work, but Desktop is closed and reopened for them. Update Power BI Desktop "
                  "(mid-2026 or later) and check File > Options > Security > Desktop Bridge is on, then reopen the report.")


def _display() -> dict:
    try:
        import ctypes
        user32 = ctypes.windll.user32
        monitors = user32.GetSystemMetrics(80)   # SM_CMONITORS
        dpi = ctypes.windll.user32.GetDpiForSystem() if hasattr(ctypes.windll.user32, "GetDpiForSystem") else 96
        scale = round(dpi / 96 * 100)
        detail = f"{monitors} monitor(s), scaling {scale}%"
        if scale > 150:
            return _check("Display", WARN, detail, "Very high scaling can misplace clicks; 100–150% is safest.")
        return _check("Display", OK, detail)
    except Exception as e:
        return _check("Display", WARN, f"unknown ({e})")


def _project_check(project) -> dict:
    if project is None:
        return _check("Project", WARN, "no project set", "Call find_projects() then set_project(path to .pbip).")
    p = project
    path = str(p.root)
    notes = []
    if "onedrive" in path.lower():
        notes.append("inside OneDrive (sync can lock files while they are saved)")
    if len(str(p.definition)) > 180:
        notes.append(f"long path ({len(str(p.definition))} chars)")
    fixes = []
    if notes:
        fixes.append("Pause OneDrive sync while editing, or keep the project in a short local folder like C:\\PBI.")
    try:
        from . import compat
        newer = compat.newer_schemas(p.definition)
    except Exception:
        newer = []
    if newer:
        notes.append("saved in report file formats newer than the bridge was tested with: " + ", ".join(newer))
        fixes.append("Edits keep the settings they do not touch, but check the result with "
                     "check_report(action='validate'), which tests the files against Microsoft's published schemas; "
                     "and use Check for updates in the PowerBI-Bridge panel.")
    if notes:
        return _check("Project", WARN, f"{p.pbip}: " + "; ".join(notes), " ".join(fixes))
    return _check("Project", OK, f"{p.pbip} (PBIR format)")


def run(project=None, instances: Optional[list[dict]] = None, quick: bool = False) -> dict:
    checks = []
    checks.append(_check("Windows", OK if sys.platform == "win32" else FAIL, sys.platform,
                         "PowerBI-Bridge needs Windows with Power BI Desktop."))
    inst = desktop_installs()
    if inst:
        checks.append(_check("Power BI Desktop", OK, "; ".join(f"{i['kind']} {i['version'] or ''}".strip() for i in inst)))
    else:
        checks.append(_check("Power BI Desktop", FAIL, "not found",
                             "Install Power BI Desktop (Microsoft Store or https://powerbi.microsoft.com/desktop)."))
    if inst:
        try:
            from . import compat
            c = compat.assess()
            checks.append(_check("Tested with this Desktop version", OK if c["status"] == "ok" else WARN,
                                 c["message"] if c["status"] == "ok" else
                                 f"installed {c['installed']}, tested {c['tested']}"
                                 + (f", checked on this PC {c['checkedHere']}" if c.get("checkedHere") else ""),
                                 "" if c["status"] == "ok" else c["message"]))
        except Exception as e:   # noqa: BLE001
            checks.append(_check("Tested with this Desktop version", WARN, f"could not check: {e}"))
    rel = _reg(r"HKLM\SOFTWARE\Microsoft\NET Framework Setup\NDP\v4\Full", "Release")
    if isinstance(rel, int) and rel >= 461808:
        checks.append(_check(".NET Framework", OK, f"release {rel} (4.7.2 or later)"))
    else:
        checks.append(_check(".NET Framework", FAIL, f"release {rel}", "Install .NET Framework 4.8 from Microsoft."))
    try:
        from . import tom
        tom.load_clr()
        checks.append(_check("Model engine libraries", OK, f"loaded from {LIB_DIR}"))
    except Exception as e:
        checks.append(_check("Model engine libraries", FAIL, str(e), "Reinstall the PowerBI-Bridge extension."))
    try:
        with tempfile.NamedTemporaryFile(dir=DATA, delete=True):
            pass
        checks.append(_check("Data folder", OK, str(DATA)))
        from . import settings
        checks.append(_check("Safe mode", OK, "on: AI apps can look but not change anything" if settings.safe_mode()
                             else "off"))
    except Exception as e:
        checks.append(_check("Data folder", FAIL, f"{DATA}: {e}", "Set PBI_BRIDGE_HOME to a writable folder."))
    if instances is None:
        try:
            from . import desktop
            instances = desktop.list_instances()
        except Exception:
            instances = []
    live = [i for i in instances if i.get("port")]
    checks.append(_check("Open reports", OK if live else WARN,
                         ", ".join(f"{i['report']} (port {i['port']})" for i in live) or "none",
                         "Open a .pbip in Power BI Desktop (open_report) for model and screenshot tools."))
    try:
        checks.append(_reload_support(live))
    except Exception as e:
        checks.append(_check("Reload without reopening", WARN, f"could not check ({e})"))
    if live and not quick:
        # canary: a Desktop update that renames the report view breaks screenshots and clicks
        import ctypes
        if live[0].get("hwnd") and ctypes.windll.user32.IsIconic(live[0]["hwnd"]):
            checks.append(_check("Report view", OK, f"{live[0]['report']} is minimized: checked when it is on screen"))
        else:
          try:
            from . import desktop
            cv = desktop.canvas(desktop.ref(live[0]), focus=False)
            n = len(cv.get("visuals", []))
            checks.append(_check("Report view", OK if n else WARN,
                                 f"{n} visuals found on the current page of {live[0]['report']}",
                                 "No visuals found: switch Desktop to Report view. If it already is, a Desktop update "
                                 "may have changed the report view. " + UI_ONLY))
          except Exception as e:
              checks.append(_check("Report view", WARN, f"not recognised ({e})",
                                   "Switch Desktop to Report view. If it already is, a Desktop update may have changed "
                                   "it. " + UI_ONLY))
    names = [i["report"].lower() for i in instances]
    if any(names.count(n) > 1 for n in names) or "untitled" in names:
        checks.append(_check("Extra Desktop windows", WARN, f"{[i['report'] for i in instances]}",
                             "Run cleanup_instances() to close blank and duplicate windows."))
    checks.append(_ui_language(instances))
    checks.append(_display())
    checks.append(_project_check(project))
    try:
        from .register import apps_status, claude_desktop_config_has, claude_extension_installed, registered
        if quick:   # config files only (the Claude Code check runs its CLI, which takes a few seconds)
            apps = {a: ok for a, ok in registered().items()}
        else:
            ext = claude_extension_installed()
            apps = {}
            for a in apps_status():
                if not a["found"]:
                    continue
                if a["key"] == "claude-code" and not a["added"] and ext:
                    apps[f"{a['label']} (gets it through Claude Desktop)"] = True
                else:
                    apps[a["label"] + (f" ({a['via']})" if a.get("via") else "")] = bool(a["added"])
        if apps:
            missing = [a for a, ok in apps.items() if not ok]
            checks.append(_check("Other AI apps", OK if not missing else WARN,
                                 ", ".join(f"{a}: {'added' if ok else 'not added'}" for a, ok in apps.items()),
                                 "Open PowerBI-Bridge (Start menu) > AI apps, or run PowerBI-Bridge.exe --install, "
                                 "to add it to " + ", ".join(missing)))
        if claude_extension_installed() and claude_desktop_config_has():
            checks.append(_check("Claude Desktop", WARN, "PowerBI-Bridge is added twice (extension and config file)",
                                 "Run PowerBI-Bridge.exe --install claude-desktop (removes the config entry), then "
                                 "restart Claude."))
    except Exception:
        pass
    if not quick:
        for name, cmd, args, why in (("Node.js", "node", ["--version"], "custom visual tools"),
                                     ("pbiviz", "pbiviz", ["--version"], "building custom visuals"),
                                     ("Git", "git", ["--version"], "git_commit_project")):
            v = _tool_version(cmd, args)
            fix = {"node": "Install Node.js LTS from nodejs.org.",
                   "pbiviz": "Run: npm i -g powerbi-visuals-tools",
                   "git": "Install Git from git-scm.com."}[cmd]
            checks.append(_check(f"{name} (optional, {why})", OK if v else WARN, v or "not found", fix))
    worst = FAIL if any(c["status"] == FAIL for c in checks) else WARN if any(c["status"] == WARN for c in checks) else OK
    from .tools import modernize   # fixes name the current tools
    checks = [{**c, "detail": modernize(c.get("detail")), "fix": modernize(c.get("fix"))} for c in checks]
    return {"overall": worst, "checks": checks}


def format_text(report: dict) -> str:
    icon = {OK: "OK  ", WARN: "WARN", FAIL: "FAIL"}
    lines = [f"PowerBI-Bridge doctor: {report['overall'].upper()}", ""]
    for c in report["checks"]:
        lines.append(f"[{icon[c['status']]}] {c['check']}: {c['detail']}")
        if c.get("fix"):
            lines.append(f"       fix: {c['fix']}")
    return "\n".join(lines)
