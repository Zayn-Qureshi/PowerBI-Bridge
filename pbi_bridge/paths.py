"""Where things live, both when run from source and as a packaged PowerBI-Bridge.exe."""
import os
import sys
from pathlib import Path

FROZEN = bool(getattr(sys, "frozen", False))
SOURCE_ROOT = Path(__file__).resolve().parent.parent

# bundled .NET libraries (Analysis Services client / TOM)
BUNDLE = Path(getattr(sys, "_MEIPASS", SOURCE_ROOT))
LIB_DIR = BUNDLE / "lib"

# writable data: backups, model snapshots
if os.environ.get("PBI_BRIDGE_HOME"):
    DATA = Path(os.environ["PBI_BRIDGE_HOME"])
elif FROZEN:
    DATA = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "PowerBI-Bridge"
else:
    DATA = SOURCE_ROOT
DATA.mkdir(parents=True, exist_ok=True)
