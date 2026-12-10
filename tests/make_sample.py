"""Writes tests/sample/: a small made-up Power BI project (PBIR report + TMDL model) used by the tests and CI.

    python tests/make_sample.py

The data is invented and lives in the model itself (DATATABLE), so the project needs no data source and no refresh.
The report visuals are added with the bridge's own functions, so the files look exactly like the ones it writes.
"""
from __future__ import annotations

import json
import shutil
import sys
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
OUT = ROOT / "tests" / "sample"
NAME = "Sample"

ROWS = [("North", "Apples", 120), ("North", "Pears", 80), ("North", "Plums", 45),
        ("South", "Apples", 200), ("South", "Pears", 60), ("South", "Plums", 95),
        ("East", "Apples", 150), ("East", "Pears", 110), ("East", "Plums", 30),
        ("West", "Apples", 90), ("West", "Pears", 140), ("West", "Plums", 75)]

SCHEMA = "https://developer.microsoft.com/json-schemas/fabric"


def tag(name: str) -> str:
    """Stable lineage tags, so regenerating gives the same files."""
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"powerbi-bridge-sample/{name}"))


def write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


def write_json(path: Path, data: dict) -> None:
    write(path, json.dumps(data, indent=2) + "\n")


def model() -> None:
    d = OUT / f"{NAME}.SemanticModel"
    write_json(d / ".platform", {"$schema": f"{SCHEMA}/gitIntegration/platformProperties/2.0.0/schema.json",
                                 "metadata": {"type": "SemanticModel", "displayName": NAME},
                                 "config": {"version": "2.0", "logicalId": tag("model")}})
    write_json(d / "definition.pbism", {"version": "4.2", "settings": {}})
    write(d / "definition" / "database.tmdl", "database\n\tcompatibilityLevel: 1606\n\n")
    write(d / "definition" / "model.tmdl",
          "model Model\n\tculture: en-US\n\tdefaultPowerBIDataSourceVersion: powerBI_V3\n"
          "\tsourceQueryCulture: en-US\n\tdataAccessOptions\n\t\tlegacyRedirects\n\t\treturnErrorValuesAsNull\n\n"
          "annotation PBI_ProTooling = [\"DevMode\"]\n\nref table Sales\n\nref cultureInfo en-US\n\n")
    write(d / "definition" / "cultures" / "en-US.tmdl", "cultureInfo en-US\n\n")
    rows = ", ".join(f'{{"{r}", "{p}", {a}}}' for r, p, a in ROWS)
    cols = ""
    for col, dtype, extra in (("Region", "string", "\t\tsummarizeBy: none\n"),
                              ("Product", "string", "\t\tsummarizeBy: none\n"),
                              ("Amount", "int64", "\t\tformatString: 0\n\t\tsummarizeBy: sum\n")):
        cols += (f"\tcolumn {col}\n\t\tdataType: {dtype}\n\t\tlineageTag: {tag('col-' + col)}\n{extra}"
                 f"\t\tisNameInferred\n\t\tsourceColumn: [{col}]\n\n")
    write(d / "definition" / "tables" / "Sales.tmdl",
          f"table Sales\n\tlineageTag: {tag('table-Sales')}\n\n"
          f"\tmeasure 'Total Sales' = SUM(Sales[Amount])\n\t\tformatString: #,0\n\t\tlineageTag: {tag('m-total')}\n\n"
          f"\tmeasure 'Average Sale' = AVERAGE(Sales[Amount])\n\t\tformatString: #,0.0\n\t\tlineageTag: {tag('m-avg')}\n\n"
          f"{cols}"
          f"\tpartition Sales = calculated\n\t\tmode: import\n"
          f"\t\tsource = DATATABLE(\"Region\", STRING, \"Product\", STRING, \"Amount\", INTEGER, {{{rows}}})\n\n")


def report_skeleton() -> None:
    d = OUT / f"{NAME}.Report"
    write_json(d / ".platform", {"$schema": f"{SCHEMA}/gitIntegration/platformProperties/2.0.0/schema.json",
                                 "metadata": {"type": "Report", "displayName": NAME},
                                 "config": {"version": "2.0", "logicalId": tag("report")}})
    write_json(d / "definition.pbir", {"version": "4.0", "datasetReference": {"byPath": {"path": f"../{NAME}.SemanticModel"}}})
    defs = d / "definition"
    write_json(defs / "version.json", {"$schema": f"{SCHEMA}/item/report/definition/versionMetadata/1.0.0/schema.json",
                                       "version": "2.0.0"})
    write_json(defs / "report.json", {
        "$schema": f"{SCHEMA}/item/report/definition/report/3.3.0/schema.json",
        "themeCollection": {"baseTheme": {"name": "CY26SU07", "type": "SharedResources",
                                          "reportVersionAtImport": {"visual": "2.11.0", "report": "3.4.0", "page": "2.3.1"}}},
        "resourcePackages": [{"name": "SharedResources", "type": "SharedResources",
                              "items": [{"name": "CY26SU07", "path": "BaseThemes/CY26SU07.json", "type": "BaseTheme"}]}],
        "settings": {"useStylableVisualContainerHeader": True, "exportDataMode": "AllowSummarized",
                     "defaultDrillFilterOtherVisuals": True, "useEnhancedTooltips": True,
                     "useDefaultAggregateDisplayName": True}})
    write_json(defs / "pages" / "pages.json", {"$schema": f"{SCHEMA}/item/report/definition/pagesMetadata/1.1.0/schema.json",
                                               "pageOrder": []})
    # Desktop's standard base theme (the same file every new report gets)
    theme = Path(__file__).with_name("base_theme_CY26SU07.json")
    dest = d / "StaticResources" / "SharedResources" / "BaseThemes" / "CY26SU07.json"
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(theme, dest)
    write(OUT / f"{NAME}.pbip", json.dumps({"version": "1.0", "artifacts": [{"report": {"path": f"{NAME}.Report"}}],
                                            "settings": {"enableAutoRecovery": True}}, indent=2) + "\n")


def visuals() -> None:
    from pbi_bridge import server as s
    s.set_project(str(OUT / f"{NAME}.pbip"))
    page = "Overview"
    steps = [
        s.add_page(page),
        s.add_textbox(page, "Fruit sales (sample data)", x=24, y=16, width=600, height=48, font_size=20),
        s.add_visual(page, "card", {"Values": ["Sales[Total Sales]"]}, title="Total sales",
                     x=24, y=80, width=280, height=120),
        s.add_visual(page, "card", {"Values": ["Sales[Average Sale]"]}, title="Average sale",
                     x=320, y=80, width=280, height=120),
        s.add_visual(page, "slicer", {"Values": ["Sales[Region]"]}, title="Region", slicer_mode="Dropdown",
                     x=616, y=80, width=280, height=120),
        s.add_visual(page, "clusteredColumnChart", {"Category": ["Sales[Product]"], "Y": ["Sales[Total Sales]"]},
                     title="Sales by product", x=24, y=216, width=600, height=480),
        s.add_visual(page, "tableEx", {"Values": ["Sales[Region]", "Sales[Total Sales]"]}, title="Sales by region",
                     x=640, y=216, width=616, height=480),
    ]
    bad = [x for x in steps if not x.get("ok", True)]
    if bad:
        sys.exit(f"sample is not valid: {bad}")
    shutil.rmtree(OUT / f"{NAME}.Report" / ".bridge_backups", ignore_errors=True)
    s._release_lock()


def main() -> None:
    shutil.rmtree(OUT, ignore_errors=True)
    model()
    report_skeleton()
    visuals()
    for junk in OUT.rglob(".bridge_*"):
        shutil.rmtree(junk, ignore_errors=True) if junk.is_dir() else junk.unlink()
    (OUT / ".pbi-bridge.lock").unlink(missing_ok=True)
    print(f"wrote {OUT}")


if __name__ == "__main__":
    main()
