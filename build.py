"""Build PowerBI-Bridge.exe and PowerBI-Bridge.mcpb from this source tree.

    .venv\\Scripts\\python.exe build.py            # exe + mcpb into dist\\
    .venv\\Scripts\\python.exe build.py --no-exe   # only regenerate manifest + mcpb

Needs: the .venv (py3.12) with requirements.txt installed, and the Analysis Services
client DLLs in lib\\ (they are bundled into the exe).
"""
from __future__ import annotations

import json
import subprocess
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DIST = ROOT / "dist"
NAME = "PowerBI-Bridge"


def version_file(version: str) -> Path:
    """Windows file properties (Details tab: File/Product version, description, company) for the exe."""
    nums = [int(x) for x in (version.split(".") + ["0", "0", "0"])[:4]]
    try:
        author = json.loads((ROOT / "manifest.json").read_text(encoding="utf-8"))["author"]["name"]
    except Exception:
        author = NAME
    t = tuple(nums)
    text = f"""VSVersionInfo(
  ffi=FixedFileInfo(filevers={t}, prodvers={t}, mask=0x3f, flags=0x0, OS=0x40004, fileType=0x1, subtype=0x0, date=(0, 0)),
  kids=[
    StringFileInfo([StringTable('040904B0', [
      StringStruct('CompanyName', '{author}'),
      StringStruct('FileDescription', 'PowerBI-Bridge: connects AI apps to Power BI Desktop'),
      StringStruct('FileVersion', '{version}'),
      StringStruct('InternalName', '{NAME}'),
      StringStruct('LegalCopyright', '{author}'),
      StringStruct('OriginalFilename', '{NAME}.exe'),
      StringStruct('ProductName', '{NAME}'),
      StringStruct('ProductVersion', '{version}')])]),
    VarFileInfo([VarStruct('Translation', [1033, 1200])])
  ]
)
"""
    out = ROOT / "build" / "version_info.txt"
    out.parent.mkdir(exist_ok=True)
    out.write_text(text, encoding="utf-8")
    return out


def checksums(files: list[Path]) -> Path:
    """SHA-256 of each package, so users can check a download is genuine (publish it next to the files)."""
    import hashlib
    lines = []
    for f in files:
        h = hashlib.sha256()
        with f.open("rb") as fh:
            for chunk in iter(lambda: fh.read(1 << 20), b""):
                h.update(chunk)
        lines.append(f"{h.hexdigest()}  {f.name}")
    out = files[0].parent / "SHA256SUMS.txt"
    out.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")   # LF: what sha256sum -c expects
    return out


def smoke_test(exe: Path) -> None:
    """The built exe must start, report its version and load the model engine before anything is packaged."""
    from pbi_bridge import __version__
    r = subprocess.run([str(exe), "--version"], capture_output=True, text=True, timeout=120)
    if r.returncode or __version__ not in r.stdout:
        sys.exit(f"smoke test failed: --version gave {r.stdout!r} {r.stderr[-500:]!r}")
    r = subprocess.run([str(exe), "--selftest"], capture_output=True, text=True, timeout=300)
    if "Live model engine (TOM/ADOMD.NET): OK" not in r.stdout:
        sys.exit(f"smoke test failed: --selftest gave {r.stdout[-1500:]!r} {r.stderr[-1500:]!r}")
    r2 = subprocess.run([str(exe), "--check", "Sample.pbip"], cwd=ROOT / "tests" / "sample", capture_output=True,
                        text=True, encoding="utf-8", timeout=300)
    if r2.returncode or "PASSED" not in r2.stdout or "not read with Microsoft" in r2.stdout:
        sys.exit(f"smoke test failed: --check gave {r2.returncode} {r2.stdout[-1500:]!r} {r2.stderr[-1500:]!r}")
    print("smoke test passed:", r.stdout.strip().splitlines()[0])


def build_exe() -> Path:
    from pbi_bridge import __version__
    if not any((ROOT / "lib").glob("Microsoft.AnalysisServices*.dll")):
        sys.exit("lib\\ has no Analysis Services DLLs.")
    cmd = [
        sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean", "--onedir", "--console",
        "--version-file", str(version_file(__version__)),
        "--name", NAME, "--icon", str(ROOT / "assets" / "icon.ico"), "--distpath", str(DIST), "--workpath", str(ROOT / "build"), "--specpath", str(ROOT / "build"),
        "--add-data", f"{ROOT / 'lib'};lib",
        "--add-data", f"{ROOT / 'tests' / 'sample'};compat_sample",   # the --compat-check report
        "--collect-all", "pythonnet", "--collect-all", "clr_loader", "--collect-all", "webview",
        "--collect-submodules", "pywinauto",
        "--collect-data", "jsonschema_specifications",
        "--copy-metadata", "mcp", "--copy-metadata", "pydantic", "--copy-metadata", "jsonschema",
        "--copy-metadata", "attrs", "--copy-metadata", "click",
        "--hidden-import", "comtypes.stream", "--hidden-import", "win32timezone",
        # never used, but pulled in by the packages above: cryptography only serves pywebview's HTTPS mode (the panel
        # does not use it, 9.8 MB); PIL's AVIF codec (7.5 MB) only opens .avif images
        "--exclude-module", "cryptography", "--exclude-module", "PIL._avif", "--exclude-module", "PIL.AvifImagePlugin",
        str(ROOT / "run_server.py"),
    ]
    subprocess.run(cmd, check=True, cwd=ROOT)
    smoke_test(DIST / NAME / f"{NAME}.exe")
    # onedir: starts faster than onefile (nothing to unpack on every launch) and trips antivirus less often
    return DIST / NAME / f"{NAME}.exe"


def tool_list() -> list[dict]:
    sys.path.insert(0, str(ROOT))
    from pbi_bridge.server import mcp  # noqa: E402

    out = []
    for t in mcp._tool_manager.list_tools():
        desc = (t.description or "").strip().splitlines()[0] if t.description else t.name
        out.append({"name": t.name, "description": desc})
    return out


def write_manifest(version: str) -> dict:
    old = json.loads((ROOT / "manifest.json").read_text(encoding="utf-8")) if (ROOT / "manifest.json").is_file() else {}
    m = {
        "manifest_version": "0.3",
        "name": "powerbi-bridge",
        "display_name": NAME,
        "version": version,
        "description": old.get("description", "Lets Claude control Power BI Desktop: live model, DAX, Power Query, report pages and visuals."),
        "long_description": old.get("long_description", ""),
        "author": {"name": "Zayn Qureshi", "url": "https://github.com/Zayn-Qureshi"},
        "server": {
            "type": "binary",
            "entry_point": f"server/{NAME}.exe",
            "mcp_config": {"command": "${__dirname}/server/" + NAME + ".exe", "args": [], "env": {}},
        },
        "tools": tool_list(),
    }
    for k in ("keywords", "license"):
        if k in old:
            m[k] = old[k]
    m["compatibility"] = {**old.get("compatibility", {}), "platforms": ["win32"]}
    (ROOT / "manifest.json").write_text(json.dumps(m, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return m


def pack(exe: Path, version: str) -> Path:
    out = DIST / f"{NAME}-{version}.mcpb"
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        z.write(ROOT / "manifest.json", "manifest.json")
        for f in sorted(exe.parent.rglob("*")):   # the exe and its _internal folder
            if f.is_file():
                z.write(f, "server/" + f.relative_to(exe.parent).as_posix())
    return out


INSTALL_CMD = """@echo off
rem Adds PowerBI-Bridge to the AI apps on this PC (Codex, Antigravity, Cursor, VS Code, Windsurf, Gemini CLI).
"%~dp0PowerBI-Bridge.exe" --install %*
pause
"""


def pack_zip(exe: Path, version: str) -> Path:
    """The same program for apps other than Claude: unzip, then run Install.cmd."""
    out = DIST / f"{NAME}-{version}-windows.zip"
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for f in sorted(exe.parent.rglob("*")):
            if f.is_file():
                z.write(f, f"{NAME}/" + f.relative_to(exe.parent).as_posix())
        z.writestr(f"{NAME}/Install.cmd", INSTALL_CMD.replace("\n", "\r\n"))
        z.write(ROOT / "README.md", f"{NAME}/README.md")
    return out


def main() -> None:
    from pbi_bridge import __version__

    DIST.mkdir(exist_ok=True)
    exe = DIST / NAME / f"{NAME}.exe"
    if "--no-exe" not in sys.argv:
        exe = build_exe()
    m = write_manifest(__version__)
    out = pack(exe, __version__)
    z = pack_zip(exe, __version__)
    sums = checksums([out, z])
    print(f"built {out} ({out.stat().st_size // 1024 // 1024} MB, {len(m['tools'])} tools, v{__version__}); {sums.name}")


if __name__ == "__main__":
    main()
