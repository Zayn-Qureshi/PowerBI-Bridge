"""Entry point: `python run_server.py` or the packaged PowerBI-Bridge.exe.

Flags:
  --selftest   load the Analysis Services libraries and list open Power BI reports, then exit
  --register   add this program to Claude Desktop's MCP config, then exit
  --doctor     check this PC (Power BI Desktop, .NET, libraries, language, display, tools) and print fixes
  --compat-check  open a sample report (never yours) and check every part of the bridge works with the
                  installed Power BI Desktop; the result is recorded for doctor/status (about 3 minutes)
  --check [path] [--fail-on error|warning] [--all] [--json]
               check Power BI projects (.pbip file, or a folder to search) from their files, without Power BI
               Desktop: for GitHub or another build server. Exit code 0 passed, 1 problems, 2 not checked
  --install [apps]    add PowerBI-Bridge to other AI apps (codex, antigravity, cursor, vscode, windsurf, gemini,
                      claude-code, claude-desktop); without a list: every app found on this PC
  --uninstall [apps]  remove it again
  --uninstall-app     remove PowerBI-Bridge from this PC (what Settings > Apps > Uninstall runs)
  --safe-mode [on|off]  read-only mode: AI apps can look at and check reports, not change them (no value: show it)
  --panel      open the control panel window (also what a double-click does)
  --serve      run the MCP server even when started from a terminal
  --version    print the version and exit
  --help       print this help and exit

Started by an AI app (stdin is a pipe) it runs the MCP server; double-clicked (stdin is a console) it opens the panel.
"""
import json
import sys
from pathlib import Path

if not getattr(sys, "frozen", False):
    sys.path.insert(0, str(Path(__file__).resolve().parent))


def selftest() -> int:
    ok = True
    try:
        from pbi_bridge import tom
        tom.load_clr()
        print("Live model engine (TOM/ADOMD.NET): OK")
    except Exception as e:
        ok = False
        print(f"Live model engine: FAILED - {e}")
    try:
        from pbi_bridge import desktop
        print("Open Power BI reports:", json.dumps([(i["report"], i["port"]) for i in desktop.list_instances()]))
    except Exception as e:
        print(f"Desktop detection: FAILED - {e}")
        ok = False
    try:
        import pbi_bridge.server as s
        print(f"MCP server: OK ({len(s.mcp._tool_manager.list_tools())} tools)")
    except Exception as e:
        ok = False
        print(f"MCP server: FAILED - {e}")
    return 0 if ok else 1


def doctor() -> int:
    from pbi_bridge import doctor as d
    rep = d.run()
    print(d.format_text(rep))
    return 1 if rep["overall"] == d.FAIL else 0


def compat_check() -> int:
    from pbi_bridge import compat
    try:
        rec = compat.run_check()
    except Exception as e:
        print(f"Compatibility check could not run: {e}")
        return 2
    return 0 if rec["passed"] else 1


def register() -> int:
    from pbi_bridge.register import register as reg
    return reg(Path(sys.executable) if getattr(sys, "frozen", False) else None)


def _apps_after(flag: str):
    i = sys.argv.index(flag)
    nxt = sys.argv[i + 1] if len(sys.argv) > i + 1 and not sys.argv[i + 1].startswith("-") else ""
    return [a.strip().lower() for a in nxt.split(",") if a.strip()] or None


if __name__ == "__main__":
    # never keep the program folder as working folder: programs started from here (Power BI Desktop) inherit it
    # and the folder could then not be updated
    import os
    started_in = Path.cwd()   # a relative path in --check starts here
    try:
        os.chdir(Path.home())
    except OSError:
        pass
    if "--check" in sys.argv:   # first: the rest of the command line is its own
        import logging
        logging.disable(logging.WARNING)
        from pbi_bridge.check import main as check
        sys.exit(check(sys.argv[sys.argv.index("--check") + 1:], started_in))
    if "--version" in sys.argv or "-V" in sys.argv:
        from pbi_bridge import __version__
        print(f"PowerBI-Bridge {__version__}")
        sys.exit(0)
    if "--help" in sys.argv or "-h" in sys.argv or "/?" in sys.argv:
        print(__doc__.strip())
        sys.exit(0)
    if "--install" in sys.argv:
        from pbi_bridge.register import install
        sys.exit(install(_apps_after("--install")))
    if "--uninstall-app" in sys.argv:
        from pbi_bridge.register import uninstall_app
        sys.exit(uninstall_app(quiet="--quiet" in sys.argv))
    if "--uninstall" in sys.argv:
        from pbi_bridge.register import uninstall
        sys.exit(uninstall(_apps_after("--uninstall")))
    if "--selftest" in sys.argv:
        sys.exit(selftest())
    if "--doctor" in sys.argv:
        sys.exit(doctor())
    if "--compat-check" in sys.argv:
        sys.exit(compat_check())
    if "--safe-mode" in sys.argv:
        from pbi_bridge import settings
        want = (_apps_after("--safe-mode") or [""])[0]
        if want not in ("", "on", "off"):
            print("Use --safe-mode on, --safe-mode off, or --safe-mode to show it.")
            sys.exit(2)
        if want:
            settings.set_safe_mode(want == "on")
        print("Safe mode is " + ("on" if settings.safe_mode() else "off"))
        sys.exit(0)
    if "--register" in sys.argv:
        sys.exit(register())
    if "--panel" in sys.argv or ("--serve" not in sys.argv and sys.stdin is not None and sys.stdin.isatty()):
        from pbi_bridge.panel import main as panel
        sys.exit(panel(_apps_after("--panel")[0] if "--panel" in sys.argv and _apps_after("--panel") else "overview"))
    from pbi_bridge.server import main
    main()
