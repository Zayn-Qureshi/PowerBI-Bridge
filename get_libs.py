"""Downloads the Analysis Services client libraries (TOM and ADOMD.NET) from nuget.org into lib/.

    python get_libs.py

They are Microsoft's files, so they are not kept in the repository; the bridge and build.py need them in lib/.
"""
from __future__ import annotations

import io
import re
import sys
import urllib.request
import zipfile
from pathlib import Path

LIB = Path(__file__).resolve().parent / "lib"

PACKAGES = {   # the versions the bridge is tested with
    "Microsoft.AnalysisServices": "19.84.1",
    "Microsoft.AnalysisServices.AdomdClient": "19.84.1",
    "Microsoft.Identity.Client": "4.56.0",
    "Microsoft.IdentityModel.Abstractions": "6.22.0",
}
REQUIRED = ("Microsoft.AnalysisServices.Core.dll", "Microsoft.AnalysisServices.dll",
            "Microsoft.AnalysisServices.Tabular.dll", "Microsoft.AnalysisServices.AdomdClient.dll")


def _framework_folder(names: list[str]) -> str:
    """The newest .NET Framework (net4x) folder under lib/ in a package: the bridge runs on .NET Framework."""
    found = {}
    for n in names:
        m = re.match(r"lib/(net4\d+)/[^/]+\.dll$", n)
        if m:
            found[m.group(1)] = int(m.group(1)[3:].ljust(3, "0"))
    if not found:
        raise SystemExit(f"no .NET Framework libraries in the package (folders: {sorted({n.split('/')[1] for n in names if n.startswith('lib/')})})")
    return max(found, key=found.get)


def fetch(package: str, version: str) -> list[str]:
    pid = package.lower()
    url = f"https://api.nuget.org/v3-flatcontainer/{pid}/{version}/{pid}.{version}.nupkg"
    with urllib.request.urlopen(url, timeout=120) as r:
        data = r.read()
    got = []
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        folder = _framework_folder(z.namelist())
        for n in z.namelist():
            if re.fullmatch(rf"lib/{folder}/[^/]+\.dll", n):
                (LIB / n.rsplit("/", 1)[1]).write_bytes(z.read(n))
                got.append(n.rsplit("/", 1)[1])
    print(f"{package} {version} ({folder}): {', '.join(got)}")
    return got


def main() -> int:
    LIB.mkdir(exist_ok=True)
    for package, version in PACKAGES.items():
        fetch(package, version)
    missing = [d for d in REQUIRED if not (LIB / d).is_file()]
    if missing:
        print(f"missing after download: {missing}")
        return 1
    print(f"lib/ ready: {len(list(LIB.glob('*.dll')))} DLLs")
    return 0


if __name__ == "__main__":
    sys.exit(main())
