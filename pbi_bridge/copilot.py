"""Is the model ready for Copilot (and any other AI that only sees names and descriptions)?"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Optional

from . import report as rpt
from .report import read_json

READS = 200   # characters of a description that Copilot uses (Microsoft: copilot-evaluate-data)
AUTO = ("LocalDateTable_", "DateTableTemplate_")
SHORT = {
    "acct": "account", "addr": "address", "amt": "amount", "avg": "average", "bal": "balance", "cat": "category",
    "cd": "code", "cnt": "count", "ctry": "country", "curr": "currency", "cust": "customer", "dept": "department",
    "desc": "description", "dt": "date", "emp": "employee", "inv": "invoice or inventory", "loc": "location",
    "mgr": "manager", "mth": "month", "nbr": "number", "num": "number", "ord": "order", "pct": "percentage",
    "prc": "price", "prod": "product", "qtr": "quarter", "qty": "quantity", "rev": "revenue", "rgn": "region",
    "sls": "sales", "tot": "total", "trx": "transaction", "txn": "transaction", "val": "value", "wk": "week",
    "yr": "year"}


# ================================================================ reading the model

def live_objects(conn: Any) -> dict:
    """{'tables': [{name, description, hidden, dateTable, columns, measures}], 'relationships': [...]}"""
    from . import tom
    tables = []
    with conn.model() as (_db, model):
        for t in model.Tables:
            row = lambda o: {"name": str(o.Name), "description": str(o.Description or ""), "hidden": bool(o.IsHidden)}   # noqa: E731
            tables.append({**row(t), "dateTable": str(t.DataCategory or "").lower() == "time",
                           "columns": [{**row(c), "dataType": str(c.DataType).lower(), "summarizeBy": str(c.SummarizeBy).lower()}
                                       for c in t.Columns if str(c.Type) != "RowNumber"],
                           "measures": [row(m) for m in t.Measures]})
        rels = [tom.relationship_info(r) for r in model.Relationships]
    return {"tables": tables, "relationships": rels}


_HEAD = re.compile(r"(table|column|measure)\s+(.+)$")


def tmdl_objects(text: str) -> list[dict]:
    """The tables in one TMDL file, as live_objects gives them. Only names, descriptions and simple properties."""
    tables: list[dict] = []
    cur: Optional[dict] = None
    notes: list[str] = []
    depth, fenced = 0, False
    for line in text.splitlines():
        s = line.strip()
        if fenced:
            fenced = s != "```"
            continue
        if not s:
            continue
        indent = len(line) - len(line.lstrip("\t "))
        if cur is not None and depth and indent > depth:   # a property of a column or measure, or its DAX
            if indent == depth + 1:
                _property(cur, s)
            fenced = s.endswith("```") and s.count("```") == 1
            continue
        if s.startswith("///"):
            notes.append(s[3:].strip())
            continue
        head = _HEAD.match(s)
        fenced = s.endswith("```") and s.count("```") == 1
        if head and (indent == 0) == (head[1] == "table"):
            cur = {"name": rpt._tmdl_name(head[2]), "description": "\n".join(notes), "hidden": False}
            depth = indent
            if head[1] == "table":
                tables.append(cur)
                cur.update({"dateTable": False, "columns": [], "measures": []})
            elif tables:
                if head[1] == "column":
                    cur.update({"dataType": "", "summarizeBy": ""})
                tables[-1][head[1] + "s"].append(cur)
        elif indent == 1 and tables and not re.match(r"(partition|hierarchy|annotation|changedProperty|calculationGroup)\b", s):
            _property(tables[-1], s)
            cur, depth = None, 0
        else:   # a partition, hierarchy, ...: what is under it is not looked at
            cur, depth = {}, indent
        notes = []
    return tables


def _property(o: dict, s: str) -> None:
    if re.match(r"isHidden(\s*:\s*true)?$", s):
        o["hidden"] = True
    elif s.startswith(("dataType:", "summarizeBy:")):
        k, v = s.split(":", 1)
        o[k] = v.strip().lower()
    elif s.replace(" ", "").lower() == "datacategory:time":
        o["dateTable"] = True


def file_objects(model_dir: Path) -> dict:
    tables: list[dict] = []
    for f in sorted((model_dir / "definition" / "tables").glob("*.tmdl")):
        tables += tmdl_objects(f.read_text(encoding="utf-8-sig"))
    bim = model_dir / "model.bim"
    if not tables and bim.is_file():
        def row(o: dict) -> dict:
            d = o.get("description") or ""
            return {"name": o["name"], "description": "\n".join(d) if isinstance(d, list) else str(d), "hidden": bool(o.get("isHidden"))}
        for t in read_json(bim).get("model", {}).get("tables", []):
            tables.append({**row(t), "dateTable": str(t.get("dataCategory", "")).lower() == "time",
                           "columns": [{**row(c), "dataType": str(c.get("dataType", "")).lower(),
                                        "summarizeBy": str(c.get("summarizeBy", "")).lower()} for c in t.get("columns", [])],
                           "measures": [row(m) for m in t.get("measures", [])]})
    return {"tables": tables, "relationships": rpt.read_model_relationships(model_dir)}


# ================================================================ the checks

def words(name: str) -> list[str]:
    """'CustAmt_total' -> ['Cust', 'Amt', 'total']"""
    return re.findall(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+|\d+|[^\W\d_a-zA-Z]+", name)


def name_problem(name: str) -> Optional[str]:
    if re.fullmatch(r"(?i)(column|table|measure|query|sheet|field|value)\s*_?\d*( \(\d+\))?", name.strip()):
        return "says nothing about what it holds"
    short = [w for w in words(name) if w.lower() in SHORT]
    if short:
        return "short for " + ", ".join(f"{SHORT[w.lower()]}" for w in short) + "?"
    odd = [w for w in words(name) if len(w) > 2 and w.isascii() and w.isalpha() and not w.isupper() and not re.search(r"(?i)[aeiouy]", w)]
    return f"unclear abbreviation {', '.join(odd)}" if odd else None


def date_tables(model: dict) -> set[str]:
    """The model's date tables: marked as one, named like one, or on the one side of a link from a date column (a
    calculated table's own column types are not in the files). Power BI's hidden automatic ones do not count."""
    types = {(t["name"], c["name"]): c["dataType"] for t in model["tables"] for c in t["columns"]}
    out = {t["name"] for t in model["tables"] if t["dateTable"]
           or re.fullmatch(r"(?i)(dim|d|tbl)?[\s_]*(dates?|calendar)[\s_]*(table|dim)?", t["name"].strip())}
    for r in model["relationships"]:
        if (r.get("cardinality") or "*:1") == "*:1" and types.get((r.get("fromTable"), r.get("fromColumn")), "").startswith("date"):
            out.add(r["toTable"])
    return {n for n in out if not str(n).startswith(AUTO)}


def findings(model: dict) -> list[dict]:
    tables = [t for t in model["tables"] if not t["name"].startswith(AUTO)]
    shown = [t for t in tables if not t["hidden"]]
    cols = [(t, c) for t in shown for c in t["columns"] if not c["hidden"]]
    meas = [(t, m) for t in shown for m in t["measures"] if not m["hidden"]]
    full = lambda t, o: f"{t['name']}[{o['name']}]"   # noqa: E731
    objects = [("table", t["name"], t) for t in shown if any(tt is t for tt, _ in cols + meas)] + \
              [("column", full(t, c), c) for t, c in cols] + [("measure", full(t, m), m) for t, m in meas]
    out: list[dict] = []

    def add(severity: str, issue: str, items: list, fix: str) -> None:
        if items:
            out.append({"severity": severity, "category": "copilot", "issue": f"{len(items)} {issue}", "detail": items[:40],
                        **({"more": len(items) - 40} if len(items) > 40 else {}), "fix": fix})

    describe = "model(action='set_property', kind='{}', name, property='Description', value='...'{})."
    for kind, severity in (("measure", "warn"), ("table", "warn"), ("column", "info")):
        add(severity, f"{kind}(s) without a description: Copilot has only the name to go by",
            [n for k, n, o in objects if k == kind and not o["description"].strip()],
            "Say what it means, its unit and when to use it, " + f"in the first {READS} characters: "
            + describe.format(kind, "" if kind == "table" else ", table"))
    add("warn", f"description(s) longer than {READS} characters: Copilot reads only the first {READS}",
        [f"{n} ({len(o['description'])} characters)" for _k, n, o in objects if len(o["description"]) > READS],
        "Put the meaning first, or shorten it.")
    add("warn", "name(s) that an AI can misread",
        [f"{n}: {name_problem(o['name'])}" for _k, n, o in objects if name_problem(o["name"])],
        "Write the name out, e.g. 'Average Price' instead of 'AvgPrc': model(action='set_property', kind, name, "
        "property='Name', value='...', table). The report's visuals follow. Ask the user first: other files or people may "
        "use the old name.")
    same: dict[str, list[str]] = {}
    for _k, n, o in objects:
        if _k != "table":
            same.setdefault(o["name"].strip().lower(), []).append(n)
    keys = {(str(r.get(f"{e}Table")).lower(), str(r.get(f"{e}Column")).lower()) for r in model["relationships"] for e in ("from", "to")}
    add("info", "name(s) used in several tables: an AI can pick the wrong one", [" = ".join(v) for v in same.values() if len(v) > 1],
        "Hide the ones nobody should use, or rename them (e.g. 'Product Name' and 'Customer Name').")
    many = {(str(r.get("fromTable")).lower(), str(r.get("fromColumn")).lower()) for r in model["relationships"]}
    add("info", "visible key column(s) that only link tables", [full(t, c) for t, c in cols if (t["name"].lower(), c["name"].lower()) in many
                                                                 and not c["dataType"].startswith("date")],
        "Hide them: model(action='set_property', kind='column', name, property='IsHidden', value=True, table).")
    add("info", "number column(s) that make no sense added up", [full(t, c) for t, c in cols if c["summarizeBy"] == "sum"
        and ({w.lower() for w in words(c["name"])} & {"id", "key", "year", "month", "day", "week", "quarter", "code", "number", "zip"})],
        "model(action='set_property', kind='column', name, property='SummarizeBy', value='None', table).")
    add("warn", "date column(s) stored as text", [full(t, c) for t, c in cols if c["dataType"] == "string" and "date" in {w.lower() for w in words(c["name"])}],
        "Change the type to date in Power Query, so 'last month' and 'this year' work.")
    linked = {k[0] for k in keys}
    if len(shown) > 1:
        add("info", "table(s) with no relationship: questions across tables will not work with them",
            [t["name"] for t in shown if t["name"].lower() not in linked and any(not c["hidden"] for c in t["columns"])],
            "Link them if they belong together (relationship(action='suggest')). A table that only feeds a slicer is fine: "
            "say so in its description.")
    dates = [full(t, c) for t, c in cols if c["dataType"].startswith("date")]
    if dates and not date_tables(model):
        add("info", "date column(s) but no date table", dates, "table(action='date') makes one; mark it as date table and link it.")
    return out


def check(conn: Any, model_dir: Optional[Path]) -> dict:
    model = live_objects(conn) if conn is not None else file_objects(model_dir)
    found = findings(model)
    order = {"warn": 0, "info": 1}
    found.sort(key=lambda f: order[f["severity"]])
    return {"source": "open model" if conn is not None else "model files", "findings": found,
            "notChecked": "Settings that only Power BI shows: 'Prep data for AI' on the Home ribbon (AI instructions, "
                          "verified answers, which fields Copilot may use), and 'Approved for Copilot' in the service."}
