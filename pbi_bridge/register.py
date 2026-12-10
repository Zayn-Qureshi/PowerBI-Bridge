"""Install PowerBI-Bridge for other AI apps (Codex, Antigravity, Cursor, VS Code, Windsurf, Gemini CLI, Claude Code,
Claude Desktop) by adding it to each app's MCP config. Every config is backed up before it is changed.

    PowerBI-Bridge.exe --install                 # copy to a fixed folder, add to every AI app found on this PC
    PowerBI-Bridge.exe --install codex,cursor    # only these apps
    PowerBI-Bridge.exe --uninstall               # remove it from every app's config
    PowerBI-Bridge.exe --register                # (old) Claude Desktop only

Claude Desktop (and Claude Code inside it) gets PowerBI-Bridge from the .mcpb file, so --install skips both unless
asked by name: --install claude-code for the stand-alone Claude Code CLI.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Callable, Optional

ROOT = Path(__file__).resolve().parent.parent
NAME = "PowerBI-Bridge"
KEY = "powerbi-bridge"
HOME = Path.home()
APPDATA = Path(os.environ.get("APPDATA", HOME / "AppData" / "Roaming"))
LOCAL = Path(os.environ.get("LOCALAPPDATA", HOME / "AppData" / "Local"))
INSTALL_DIR = LOCAL / NAME / "app"

# Variables the server needs to find Power BI Desktop, .NET and its data folder. Codex passes only a few
# variables to MCP servers unless they are listed.
WINDOWS_ENV = ["SystemRoot", "windir", "ComSpec", "PATHEXT", "TEMP", "TMP", "USERPROFILE", "USERNAME", "APPDATA",
               "LOCALAPPDATA", "ProgramFiles", "ProgramFiles(x86)", "ProgramData", "PROCESSOR_ARCHITECTURE"]


# ================================================================ what to run

def server_entry() -> tuple[str, list[str], dict]:
    """(command, args, env) for the installed copy, or for the source tree when run from source."""
    if getattr(sys, "frozen", False):
        return str(INSTALL_DIR / f"{NAME}.exe"), [], {}
    return sys.executable, [str(ROOT / "run_server.py")], {"PBI_BRIDGE_HOME": str(ROOT), "PYTHONUTF8": "1"}


def _build_stamp(folder: Path) -> str:
    from . import __version__
    exe = folder / f"{NAME}.exe"
    st = exe.stat()
    return f"{__version__} {st.st_size} {int(st.st_mtime)}"


def copy_program() -> str:
    """Put the exe folder at a fixed place, so app configs don't point into Claude's extension folder or Downloads,
    and set it up as a Windows app (Start menu, desktop shortcut, Settings > Apps entry)."""
    if not getattr(sys, "frozen", False):
        return "running from source: configs point at run_server.py"
    src = Path(sys.executable).resolve().parent
    stamp_file = INSTALL_DIR / "VERSION"
    if src == INSTALL_DIR.resolve():
        integrate()
        return f"already installed in {INSTALL_DIR}"
    stamp = _build_stamp(src)
    if stamp_file.is_file() and stamp_file.read_text(encoding="utf-8").strip() == stamp:
        integrate()
        return f"this build is already installed in {INSTALL_DIR}"
    new = INSTALL_DIR.with_name("app.new")
    shutil.rmtree(new, ignore_errors=True)
    shutil.copytree(src, new)
    if INSTALL_DIR.exists():
        old = INSTALL_DIR.with_name(f"app.old-{time.strftime('%Y%m%d-%H%M%S')}")
        try:
            INSTALL_DIR.rename(old)
        except OSError:
            # a program started from an older version may still use the folder as its working folder (Power BI
            # Desktop, for one): the folder can't move, but its files can be replaced if none of them is running
            try:
                with open(INSTALL_DIR / f"{NAME}.exe", "r+b"):   # fails while any copy of it is running,
                    pass                                          # so files are never half replaced
                shutil.copytree(new, INSTALL_DIR, dirs_exist_ok=True)
            except OSError:
                raise InUse(f"{INSTALL_DIR} is in use: close the AI apps that run PowerBI-Bridge (Codex, Cursor, "
                            "Antigravity, VS Code, ...) and the PowerBI-Bridge window, then try again.")
            finally:
                shutil.rmtree(new, ignore_errors=True)
            stamp_file.write_text(stamp, encoding="utf-8")
            integrate()
            return f"updated in {INSTALL_DIR}"
        shutil.rmtree(old, ignore_errors=True)
    new.rename(INSTALL_DIR)
    stamp_file.write_text(stamp, encoding="utf-8")
    integrate()
    return f"installed in {INSTALL_DIR}"


class InUse(SystemExit):
    pass


START_LNK = APPDATA / "Microsoft" / "Windows" / "Start Menu" / "Programs" / f"{NAME}.lnk"
UNINSTALL_KEY = rf"Software\Microsoft\Windows\CurrentVersion\Uninstall\{NAME}"


def _desktop_dir() -> Path:
    try:
        import ctypes
        from ctypes import wintypes
        buf = ctypes.create_unicode_buffer(wintypes.MAX_PATH)
        ctypes.windll.shell32.SHGetFolderPathW(None, 0x0010, None, 0, buf)   # CSIDL_DESKTOPDIRECTORY (OneDrive-aware)
        if buf.value:
            return Path(buf.value)
    except Exception:
        pass
    return HOME / "Desktop"


def _shortcut(lnk: Path, exe: Path) -> bool:
    from .proc import run
    ps = ("$s=(New-Object -ComObject WScript.Shell).CreateShortcut($env:LNK);$s.TargetPath=$env:EXE;"
          "$s.Arguments='--panel';$s.WorkingDirectory=$env:USERPROFILE;$s.IconLocation=$env:EXE+',0';"
          "$s.Description='PowerBI-Bridge control panel';$s.Save()")
    try:
        lnk.parent.mkdir(parents=True, exist_ok=True)
        run(["powershell", "-NoProfile", "-Command", ps], timeout=30,
            env={**os.environ, "LNK": str(lnk), "EXE": str(exe), "DIR": str(exe.parent)})
    except Exception:
        return False
    return lnk.is_file()


def integrate() -> dict:
    """Start menu + desktop shortcuts and an entry in Settings > Apps (per user, no admin rights needed)."""
    from . import __version__
    exe = INSTALL_DIR / f"{NAME}.exe"
    if not exe.is_file() or os.name != "nt":
        return {}
    out = {"startMenu": _shortcut(START_LNK, exe), "desktop": _shortcut(_desktop_dir() / f"{NAME}.lnk", exe)}
    try:
        import winreg
        size_kb = sum(f.stat().st_size for f in INSTALL_DIR.rglob("*") if f.is_file()) // 1024
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, UNINSTALL_KEY) as k:
            for name, value in (("DisplayName", NAME), ("DisplayVersion", __version__),
                                ("Publisher", "PowerBI-Bridge"), ("DisplayIcon", f"{exe},0"),
                                ("InstallLocation", str(INSTALL_DIR)),
                                ("UninstallString", f'"{exe}" --uninstall-app'),
                                ("QuietUninstallString", f'"{exe}" --uninstall-app --quiet'),
                                ("Comments", "Connects AI apps (Claude, Codex, Antigravity, ...) to Power BI Desktop")):
                winreg.SetValueEx(k, name, 0, winreg.REG_SZ, value)
            for name, value in (("NoModify", 1), ("NoRepair", 1), ("EstimatedSize", size_kb)):
                winreg.SetValueEx(k, name, 0, winreg.REG_DWORD, value)
        out["appsList"] = True
    except OSError:
        out["appsList"] = False
    return out


def uninstall_app(quiet: bool = False) -> int:
    """Remove PowerBI-Bridge from every AI app, the shortcuts, the Settings > Apps entry and the program folder.
    Report backups (in each project folder) and model snapshots (%LOCALAPPDATA%\\PowerBI-Bridge) are kept."""
    if not quiet:
        import ctypes
        if ctypes.windll.user32.MessageBoxW(
                None, "Remove PowerBI-Bridge from this PC and from your AI apps?\n\n"
                      "Report backups and model snapshots are kept.", f"Uninstall {NAME}", 0x24) != 6:   # Yes/No
            return 1
    for c in _clients():
        try:   # Claude Desktop: removes the config entry only; a .mcpb extension is removed in Claude itself
            if c.detect():
                c.remove()
        except Exception:
            pass
    for lnk in (START_LNK, _desktop_dir() / f"{NAME}.lnk"):
        try:
            lnk.unlink()
        except OSError:
            pass
    try:
        import winreg
        winreg.DeleteKey(winreg.HKEY_CURRENT_USER, UNINSTALL_KEY)
    except OSError:
        pass
    # the running exe lives in the folder: delete it from a separate process once this one has exited
    if INSTALL_DIR.exists():
        subprocess.Popen(f'cmd /c ping -n 3 127.0.0.1 >nul & rmdir /s /q "{INSTALL_DIR}"',
                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) | 0x00000008,   # DETACHED_PROCESS
                         cwd=str(HOME), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if not quiet:
        import ctypes
        ctypes.windll.user32.MessageBoxW(None, "PowerBI-Bridge was removed. Restart your AI apps.", f"Uninstall {NAME}", 0x40)
    return 0


# ================================================================ config helpers

def _backup(p: Path) -> None:
    if p.is_file():
        shutil.copy2(p, p.with_name(f"{p.name}.backup-{time.strftime('%Y%m%d-%H%M%S')}"))


def _load_json(p: Path) -> dict:
    if not p.is_file():
        return {}
    raw = p.read_text(encoding="utf-8-sig").strip()
    if not raw:
        return {}
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        # VS Code style files may hold comments / trailing commas
        txt = re.sub(r"^\s*//.*$", "", raw, flags=re.M)
        txt = re.sub(r",(\s*[}\]])", r"\1", txt)
        return json.loads(txt)


def _save_json(p: Path, data: dict) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    _backup(p)
    tmp = p.with_suffix(p.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    tmp.replace(p)


def _json_client(path: Path, section: str, key: str, extra: Optional[dict] = None):
    def add(entry: dict) -> str:
        data = _load_json(path)
        data.setdefault(section, {})[key] = {**(extra or {}), **entry}
        _save_json(path, data)
        return str(path)

    def remove() -> str:
        data = _load_json(path)
        if key in data.get(section, {}):
            del data[section][key]
            _save_json(path, data)
            return str(path)
        return ""
    return add, remove


LEGACY_ENV = ("PBI_BRIDGE_TOOLS",)   # settings older versions wrote; no longer used


def _targets(candidates: list[Path]) -> list[Path]:
    """Config files to write for an app with several known locations (apps move their config between versions):
    every one that exists; otherwise the first whose folder exists; otherwise the first."""
    existing = [p for p in candidates if p.is_file()]
    if existing:
        return existing
    return [next((p for p in candidates if p.parent.is_dir()), candidates[0])]


def _multi_json_client(candidates: list[Path], section: str, key: str, extra: Optional[dict] = None):
    def add(entry: dict) -> str:
        clean = dict(entry)
        if clean.get("env"):
            clean["env"] = {k: v for k, v in clean["env"].items() if k not in LEGACY_ENV}
            if not clean["env"]:
                del clean["env"]
        return ", ".join(_json_client(p, section, key, extra)[0](clean) for p in _targets(candidates))

    def remove() -> str:
        return ", ".join(r for p in candidates if p.is_file() and (r := _json_client(p, section, key)[1]()))
    return add, remove


# ---------------------------------------------------------------- Codex (TOML)

def _codex_path() -> Path:
    return Path(os.environ.get("CODEX_HOME", HOME / ".codex")) / "config.toml"


def _toml_str(s: str) -> str:
    return json.dumps(s)   # a JSON string is a valid TOML basic string


def _codex_strip(text: str) -> str:
    """Remove the [mcp_servers.powerbi-bridge] table and its sub-tables."""
    out, skip = [], False
    for line in text.splitlines():
        m = re.match(r"\s*\[([^\]]+)\]\s*$", line)
        if m:
            name = m.group(1).strip()
            skip = name in (f"mcp_servers.{KEY}", f'mcp_servers."{KEY}"') or name.startswith(f"mcp_servers.{KEY}.")
        if not skip:
            out.append(line)
    return "\n".join(out).rstrip() + ("\n" if out else "")


def codex_add(entry: dict) -> str:
    p = _codex_path()
    text = p.read_text(encoding="utf-8") if p.is_file() else ""
    block = [f"[mcp_servers.{KEY}]",
             f"command = {_toml_str(entry['command'])}",
             f"args = [{', '.join(_toml_str(a) for a in entry['args'])}]",
             "startup_timeout_sec = 60",
             "tool_timeout_sec = 600   # report edits close and reopen Power BI Desktop",
             f"env_vars = [{', '.join(_toml_str(v) for v in WINDOWS_ENV)}]"]
    if entry.get("env"):
        block.append("env = { " + ", ".join(f"{json.dumps(k)} = {_toml_str(v)}" for k, v in entry["env"].items()) + " }")
    new = _codex_strip(text)
    new = (new + "\n" if new.strip() else "") + "\n".join(block) + "\n"
    p.parent.mkdir(parents=True, exist_ok=True)
    _backup(p)
    p.write_text(new, encoding="utf-8")
    return str(p)


def codex_remove() -> str:
    p = _codex_path()
    if not p.is_file():
        return ""
    text = p.read_text(encoding="utf-8")
    new = _codex_strip(text)
    if new != text:
        _backup(p)
        p.write_text(new, encoding="utf-8")
        return str(p)
    return ""


# ---------------------------------------------------------------- Claude Code (its own CLI)

def _claude_cli() -> Optional[str]:
    local = HOME / ".local" / "bin" / "claude.exe"
    return shutil.which("claude") or (str(local) if local.is_file() else None)


def claude_code_add(entry: dict) -> str:
    cli = _claude_cli()
    subprocess.run([cli, "mcp", "remove", "--scope", "user", KEY], capture_output=True, text=True)
    cmd = [cli, "mcp", "add", "--scope", "user"]
    for k, v in entry.get("env", {}).items():
        cmd += ["-e", f"{k}={v}"]
    r = subprocess.run(cmd + [KEY, "--", entry["command"], *entry["args"]], capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError((r.stderr or r.stdout).strip())
    return "claude mcp (user scope)"


def claude_code_remove() -> str:
    r = subprocess.run([_claude_cli(), "mcp", "remove", "--scope", "user", KEY], capture_output=True, text=True)
    return "claude mcp (user scope)" if r.returncode == 0 else ""


# ---------------------------------------------------------------- Claude Desktop

def _claude_desktop_paths() -> list[Path]:
    found = [APPDATA / "Claude" / "claude_desktop_config.json"]
    pk = LOCAL / "Packages"
    if pk.is_dir():
        found += [d / "LocalCache" / "Roaming" / "Claude" / "claude_desktop_config.json" for d in pk.glob("Claude_*")]
    existing = [p for p in found if p.is_file()]
    return existing or found[:1]


def _claude_roots() -> list[Path]:
    roots = [APPDATA / "Claude"]
    pk = LOCAL / "Packages"
    if pk.is_dir():
        roots += [d / "LocalCache" / "Roaming" / "Claude" for d in pk.glob("Claude_*")]
    return roots


def claude_desktop_installed() -> bool:
    pk = LOCAL / "Packages"
    return (any(r.is_dir() for r in _claude_roots()) or (LOCAL / "AnthropicClaude").is_dir()
            or (pk.is_dir() and any(pk.glob("Claude_*"))))


def claude_extension_installed() -> bool:
    """True when PowerBI-Bridge was installed in Claude as an extension (.mcpb)."""
    for r in _claude_roots():
        ext = r / "Claude Extensions"
        if ext.is_dir() and any(ext.glob("*powerbi-bridge*")):
            return True
    return False


def claude_desktop_config_has() -> bool:
    return any(k in _load_json(p).get("mcpServers", {}) for p in _claude_desktop_paths() if p.is_file()
               for k in (KEY, NAME))


def claude_desktop_add(entry: dict) -> str:
    if claude_extension_installed():   # never add it twice
        dup = claude_desktop_config_has() and claude_desktop_remove()
        return "already has the PowerBI-Bridge extension (.mcpb), nothing to add" + (
            "; removed the duplicate config entry" if dup else "")
    return ", ".join(_json_client(p, "mcpServers", KEY)[0](entry) for p in _claude_desktop_paths())


def claude_desktop_remove() -> str:
    return ", ".join(r for p in _claude_desktop_paths() for k in (KEY, NAME)   # NAME: written by 1.1
                     if (r := _json_client(p, "mcpServers", k)[1]()))


# ================================================================ the apps

class Client:
    def __init__(self, key: str, label: str, detect: Callable[[], bool], add: Callable[[dict], str],
                 remove: Callable[[], str], profile: str, config: Optional[Path] = None, section: str = "mcpServers",
                 auto: bool = True, configs: Optional[list[Path]] = None):
        self.key, self.label, self.detect, self.add, self.remove = key, label, detect, add, remove
        self.profile, self.section, self.auto = profile, section, auto
        self.configs = configs or ([config] if config else [])
        self.config = _targets(self.configs)[0] if configs else config


def _clients() -> list[Client]:
    # newer Antigravity reads ~/.gemini/config/ (it leaves a .migrated marker there); older ones ~/.gemini/antigravity/
    ag = [HOME / ".gemini" / "config" / "mcp_config.json", HOME / ".gemini" / "antigravity" / "mcp_config.json"]
    cursor = HOME / ".cursor" / "mcp.json"
    vscode = [APPDATA / "Code" / "User" / "mcp.json", APPDATA / "Code - Insiders" / "User" / "mcp.json"]
    windsurf = [HOME / ".codeium" / "windsurf" / "mcp_config.json", HOME / ".codeium" / "windsurf-next" / "mcp_config.json"]
    gemini = HOME / ".gemini" / "settings.json"
    vs_ext = HOME / ".vscode" / "extensions"
    return [
        # Codex: the CLI, the app and the VS Code extension all read ~/.codex/config.toml
        Client("codex", "Codex", lambda: _codex_path().parent.is_dir() or bool(shutil.which("codex"))
               or any(vs_ext.glob("openai.chatgpt-*")), codex_add, codex_remove, "full", _codex_path(), ""),
        # Antigravity allows 100 MCP tools in total across all servers: 26 leave plenty of room
        Client("antigravity", "Antigravity",
               lambda: any(p.parent.is_dir() for p in ag) or (LOCAL / "Programs" / "Antigravity").is_dir(),
               *_multi_json_client(ag, "mcpServers", KEY), "full", configs=ag),
        Client("cursor", "Cursor", lambda: cursor.parent.is_dir(), *_multi_json_client([cursor], "mcpServers", KEY),
               "full", configs=[cursor]),
        Client("vscode", "VS Code (Copilot agent mode)", lambda: any(p.parent.is_dir() for p in vscode),
               *_multi_json_client(vscode, "servers", KEY, {"type": "stdio"}), "full", section="servers", configs=vscode),
        Client("windsurf", "Windsurf", lambda: any(p.parent.is_dir() for p in windsurf),
               *_multi_json_client(windsurf, "mcpServers", KEY), "full", configs=windsurf),
        Client("gemini", "Gemini CLI", lambda: gemini.is_file() and bool(shutil.which("gemini")),
               *_json_client(gemini, "mcpServers", KEY, {"timeout": 600000}), "full", gemini),
        # Claude Desktop: written to its config file (no .mcpb needed); skipped when the .mcpb extension is there
        Client("claude-desktop", "Claude Desktop", claude_desktop_installed, claude_desktop_add, claude_desktop_remove,
               "full", _claude_desktop_paths()[0]),
        # Claude Code inside the Claude app gets the bridge through Claude Desktop: automatic only for the
        # stand-alone CLI on a PC without Claude Desktop, so tools never show up twice
        Client("claude-code", "Claude Code (command line)", lambda: bool(_claude_cli()), claude_code_add,
               claude_code_remove, "full", auto=not claude_desktop_installed()),
    ]


def install(only: Optional[list[str]] = None) -> int:
    clients = _clients()
    if only:
        unknown = [o for o in only if o not in {c.key for c in clients}]
        if unknown:
            print(f"Unknown app(s): {unknown}. Known: {[c.key for c in clients]}")
            return 1
        chosen = [c for c in clients if c.key in only]
    else:
        chosen = [c for c in clients if c.auto and c.detect()]
    print(copy_program())   # the program is installed even when no AI app is there yet
    if not chosen:
        print("No supported AI app found. Name one: --install codex | antigravity | cursor | vscode | windsurf | "
              "gemini | claude-code | claude-desktop")
        return 1
    command, args, env = server_entry()
    failed = 0
    for c in chosen:
        e = dict(env)
        if c.profile != "full":
            e["PBI_BRIDGE_TOOLS"] = c.profile
        entry = {"command": command, "args": args, **({"env": e} if e else {})}
        try:
            where = c.add(entry)
            if where.startswith("already has"):
                print(f"  [skip] {c.label}: {where}")
            else:
                print(f"  [ok]   {c.label}: {where}" + ("  (core tool set)" if c.profile != "full" else ""))
        except Exception as ex:
            failed += 1
            print(f"  [fail] {c.label}: {ex}")
    print("Restart those apps (or reload their MCP servers) to see PowerBI-Bridge.")
    return 1 if failed else 0


def uninstall(only: Optional[list[str]] = None) -> int:
    for c in _clients():
        if only and c.key not in only:
            continue
        try:
            where = c.remove() if (only or c.detect()) else ""
            if where:
                print(f"  removed from {c.label}: {where}")
        except Exception as ex:
            print(f"  [fail] {c.label}: {ex}")
    return 0


def registered() -> dict:
    """{app: True/False} for apps found on this PC whose config file we can read (used by doctor)."""
    out = {}
    for c in _clients():
        if not c.config or not c.detect():
            continue
        try:
            if c.key == "claude-desktop":
                out[c.label] = claude_extension_installed() or claude_desktop_config_has()
            elif c.key == "codex":
                out[c.label] = c.config.is_file() and f"[mcp_servers.{KEY}]" in c.config.read_text(encoding="utf-8")
            else:
                files = [p for p in c.configs if p.is_file()] or [c.config]
                out[c.label] = all(KEY in _load_json(p).get(c.section, {}) for p in files)
        except Exception:
            pass
    return out


def _tool_count() -> int:
    from .tools import GROUPS, KEEP
    return len(GROUPS) + len(KEEP)


# which program each AI app runs as (lower-case exe name, or a prefix ending in '*')
APP_EXES = {"codex": ("codex*",), "antigravity": ("antigravity.exe",), "cursor": ("cursor.exe",),
            "vscode": ("code.exe",), "windsurf": ("windsurf.exe",), "claude-desktop": ("claude.exe",),
            "claude-code": ("claude.exe",)}


def _processes() -> dict[int, tuple[int, str]]:
    """{pid: (parent pid, exe name)} for every process (Toolhelp snapshot: fast, no WMI)."""
    import ctypes
    from ctypes import wintypes

    class PE(ctypes.Structure):
        _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD), ("th32ProcessID", wintypes.DWORD),
                    ("th32DefaultHeapID", ctypes.c_size_t), ("th32ModuleID", wintypes.DWORD),
                    ("cntThreads", wintypes.DWORD), ("th32ParentProcessID", wintypes.DWORD),
                    ("pcPriClassBase", ctypes.c_long), ("dwFlags", wintypes.DWORD), ("szExeFile", ctypes.c_wchar * 260)]
    k32 = ctypes.windll.kernel32
    k32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    snap = k32.CreateToolhelp32Snapshot(0x2, 0)
    out = {}
    try:
        e = PE()
        e.dwSize = ctypes.sizeof(PE)
        ok = k32.Process32FirstW(snap, ctypes.byref(e))
        while ok:
            out[e.th32ProcessID] = (e.th32ParentProcessID, e.szExeFile.lower())
            ok = k32.Process32NextW(snap, ctypes.byref(e))
    finally:
        k32.CloseHandle(snap)
    return out


def _exe_path(pid: int) -> str:
    import ctypes
    from ctypes import wintypes
    h = ctypes.windll.kernel32.OpenProcess(0x1000, False, pid)   # PROCESS_QUERY_LIMITED_INFORMATION
    if not h:
        return ""
    try:
        buf, n = ctypes.create_unicode_buffer(1024), wintypes.DWORD(1024)
        ok = ctypes.windll.kernel32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(n))
        return buf.value.lower() if ok else ""
    finally:
        ctypes.windll.kernel32.CloseHandle(h)


def _app_of(pid: int, name: str) -> Optional[str]:
    hits = [k for k, pats in APP_EXES.items()
            if any(name == p or (p.endswith("*") and name.startswith(p[:-1])) for p in pats)]
    if "claude-desktop" in hits:   # the same exe name: the Claude app vs the stand-alone Claude Code CLI
        path = _exe_path(pid)
        cli = "\\.local\\bin\\" in path or "\\npm\\" in path or "node_modules" in path
        hits = ["claude-code" if cli else "claude-desktop"]
    return hits[0] if hits else None


def live_connections() -> dict:
    """{'running': {app keys running now}, 'connected': {app keys running a PowerBI-Bridge server now}}."""
    if os.name != "nt":
        return {"running": set(), "connected": set()}
    procs = _processes()
    running = {a for pid, (_, n) in procs.items() if (a := _app_of(pid, n))}
    connected = set()
    for pid, (ppid, name) in procs.items():
        if name != f"{NAME.lower()}.exe":
            continue
        for _ in range(6):   # walk up: app -> (shell / node) -> PowerBI-Bridge.exe
            if ppid not in procs:
                break
            pname = procs[ppid][1]
            app = _app_of(ppid, pname)
            if app:
                connected.add(app)
                break
            ppid = procs[ppid][0]
    return {"running": running, "connected": connected}


def apps_status() -> list[dict]:
    """Every supported app: found on this PC? PowerBI-Bridge added? Which tool set?"""
    reg = registered()
    try:
        live = live_connections()
    except Exception:
        live = {"running": set(), "connected": set()}
    out = []
    for c in _clients():
        found = False
        try:
            found = c.detect()
        except Exception:
            pass
        added = reg.get(c.label)
        via = ""
        if c.key == "claude-desktop":
            via = "extension" if claude_extension_installed() else ("config" if claude_desktop_config_has() else "")
            added = bool(via)
        elif c.key == "claude-code" and found:
            try:
                from .proc import run
                r = run([_claude_cli(), "mcp", "get", KEY], timeout=20)
                added = r.returncode == 0
            except Exception:
                added = None
        out.append({"key": c.key, "label": c.label, "found": found, "added": bool(added), "via": via,
                    "auto": c.auto, "running": c.key in live["running"], "connected": c.key in live["connected"],
                    "tools": f"all {_tool_count()}",
                    "config": ", ".join(str(p) for p in ([p for p in c.configs if p.is_file()] or [c.config]) if p)
                              if c.configs else str(c.config or ""),
                    "oldSettings": _has_legacy(c)})
    return out


def _has_legacy(c: Client) -> bool:
    """An old entry (e.g. with PBI_BRIDGE_TOOLS) in one of the app's config files: Add rewrites it."""
    for p in c.configs:
        try:
            e = _load_json(p).get(c.section, {}).get(KEY) if p.is_file() and p.suffix == ".json" else None
        except Exception:
            e = None
        if e and any(k in (e.get("env") or {}) for k in LEGACY_ENV):
            return True
    return False


def mcp_json() -> str:
    """The MCP server entry as JSON, for any other AI app (paste it into its MCP settings)."""
    command, args, env = server_entry()
    entry = {"command": command, "args": args, **({"env": env} if env else {})}
    return json.dumps({"mcpServers": {KEY: entry}}, indent=2)


def add_app(key: str) -> str:
    c = next(c for c in _clients() if c.key == key)
    note = copy_program()
    command, args, env = server_entry()
    e = dict(env)
    if c.profile != "full":
        e["PBI_BRIDGE_TOOLS"] = c.profile
    where = c.add({"command": command, "args": args, **({"env": e} if e else {})})
    return f"{note}; added to {where}"


def remove_app(key: str) -> str:
    c = next(c for c in _clients() if c.key == key)
    return c.remove() or "it was not there"


def register(exe: Path | None = None) -> int:
    """Old entry point (--register): Claude Desktop only."""
    return install(["claude-desktop"])


def main() -> int:
    return install()


if __name__ == "__main__":
    sys.exit(main())
