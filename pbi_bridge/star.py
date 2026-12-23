"""Is the model a star schema: fact tables (what happened) in the middle, each linked to the tables that describe it?"""
from __future__ import annotations

import re
import time
from pathlib import Path
from typing import Any, Optional

from .copilot import AUTO, date_tables, file_objects, live_objects

TEXTS = 3   # this many descriptive text columns in a fact table are worth a table of their own
CHECK_SECONDS = 20


def keyish(n: str) -> bool:
    """Named like a key: ID, CustomerID, Customer_Key, Order No, ProductCode, SKU."""
    return bool(re.search(r"(?:^|[\s_\-.])(?:id|key|code|no|num|number|sku|guid)$", n, re.I)
                or re.search(r"[a-z0-9](?:ID|Id|Key|Code|No|Num|Number|SKU|Sku|Guid)$", n))


def _links(model: dict) -> list[dict]:
    """The relationships, always from the many side: {from, fromColumn, to, toColumn, kind, both, active}."""
    out = []
    for r in model["relationships"]:
        if not (r.get("fromTable") and r.get("toTable")) or str(r["toTable"]).startswith(AUTO) or str(r["fromTable"]).startswith(AUTO):
            continue
        a, b = (r["fromTable"], r.get("fromColumn")), (r["toTable"], r.get("toColumn"))
        kind = r.get("cardinality") or "*:1"
        if kind == "1:*":
            a, b, kind = b, a, "*:1"
        out.append({"from": a[0], "fromColumn": a[1], "to": b[0], "toColumn": b[1], "kind": kind,
                    "both": "both" in str(r.get("crossFilter") or "").lower(), "active": r.get("active", True) is not False})
    return out


def _text(k: dict) -> str:
    return f"{k['from']}[{k['fromColumn']}] -> {k['to']}[{k['toColumn']}]"


def analyse(model: dict) -> dict:
    """{'verdict', 'tables': {role: [names]}, 'links': [...], 'findings': [...]} from names, types and relationships."""
    tables = {t["name"]: t for t in model["tables"] if not t["name"].startswith(AUTO)}
    links = [k for k in _links(model) if k["from"] in tables and k["to"] in tables]
    many, one = {}, {}
    for k in links:
        if k["kind"] == "*:1":
            many.setdefault(k["from"], []).append(k)
            one.setdefault(k["to"], []).append(k)
    linked = {k[e] for k in links for e in ("from", "to")}
    shown = lambda t: [c for c in t["columns"] if not c["hidden"] and not t["hidden"]]   # noqa: E731
    dates = date_tables(model) & set(tables)
    keys = {(k["from"], k["fromColumn"]) for k in links} | {(k["to"], k["toColumn"]) for k in links}

    def dated(name: str) -> bool:
        """Linked to the date table. In the middle of a chain that makes it a fact table of its own (an order header)
        rather than a description (a product that links on to its category)."""
        return any(k["to"] in dates and k["active"] for k in many.get(name, []))

    def undecided(name: str) -> bool:
        """In the middle of a chain with a date nothing links: an order header, or a store with its opening date."""
        return any(c["dataType"].startswith("date") for c in tables[name]["columns"]) and not any(dated(k["from"]) for k in one[name])

    role: dict[str, str] = {}
    for n, t in tables.items():
        if n in dates and n not in many:
            role[n] = "date"
        elif n in many and n in one:
            role[n] = "fact" if dated(n) else "unclear" if undecided(n) else "dimension"
        elif n in many:
            role[n] = "fact"
        elif n in one:
            role[n] = "dimension"
        elif n in linked:
            role[n] = "unclear"
        elif t["measures"] and not shown(t):
            role[n] = "measures"
        else:
            role[n] = "unlinked"
    of = lambda *r: [n for n in tables if role[n] in r]   # noqa: E731
    numbers = lambda t: [c for c in t["columns"] if c["summarizeBy"] in ("sum", "average", "count")   # noqa: E731
                         or c["dataType"] in ("double", "decimal") or (c["dataType"] == "int64" and c["summarizeBy"] != "none"
                                                                       and not keyish(c["name"]))]
    alone = [n for n in of("unlinked") if shown(tables[n])]
    flat = [n for n in alone if numbers(tables[n]) and not of("fact")]   # one table with everything in it
    out: list[dict] = []

    def add(severity: str, issue: str, items: list, fix: str) -> None:
        if items:
            out.append({"severity": severity, "category": "star schema", "issue": f"{len(items)} {issue}", "detail": items[:30],
                        **({"more": len(items) - 30} if len(items) > 30 else {}), "fix": fix})

    add("warn", "link(s) between two fact tables: numbers can be counted twice, or filters do not reach both",
        [_text(k) for k in links if k["active"] and k["kind"] == "*:1" and role[k["from"]] == role[k["to"]] == "fact"],
        "Link both facts to the same describing tables (date, customer, product) instead of to each other, or bring the "
        "header's columns into the detail table in Power Query.")
    add("warn", "many-to-many link(s): totals can look wrong, as the parts add up to more than the total",
        [_text(k) for k in links if k["kind"] == "*:*"],
        "Make a table that has each value once (table(action='calculated', expression=\"DISTINCT('Table'[Column])\")) and link "
        "both tables to it, many-to-one.")
    add("warn", "link(s) that filter in both directions: slower, and can give surprising numbers",
        [_text(k) for k in links if k["both"] and k["kind"] != "1:1"],
        "relationship(action='update', relationship='...', cross_filter='single'), unless a visual needs it: compare its "
        "numbers before and after.")
    add("info", "one-to-one link(s): two tables that could be one", [_text(k) for k in links if k["kind"] == "1:1"],
        "Merge them in Power Query, unless they are kept apart on purpose (for example for row-level security).")
    chained = [n for n in of("unclear") if n in many and n in one]
    add("info", "table(s) in the middle of a chain that can be two things: events of their own (such as order headers), or a "
        "description (such as stores with an opening date)",
        [f"{n}: {', '.join(c['name'] for c in tables[n]['columns'] if c['dataType'].startswith('date'))}" for n in chained],
        "Ask the user which it is. Events: link the date to a date table and link the detail table to the same describing "
        "tables. A description: it is fine as it is.")
    # a chain fact -> product -> category. Fine when the last table also describes another table directly.
    add("info", "describing table(s) that link on to another one (a snowflake)",
        [_text(k) for n in of("dimension") for k in many.get(n, []) if k["active"] and k["to"] not in dates
         and {x["from"] for x in one[k["to"]]} == {n}],
        "Merge the outer table's columns into the inner one in Power Query: one table to filter by, and faster. It works as "
        "it is, so it is a matter of ease, not of wrong numbers.")
    for n in of("fact") + flat:
        texts = [c["name"] for c in shown(tables[n]) if c["dataType"] == "string" and (n, c["name"]) not in keys and not keyish(c["name"])]
        need = TEXTS + 1 if n in flat else TEXTS
        if len(texts) >= need:
            add("warn" if n in flat else "info", f"text column(s) in {n} that describe rather than count: every row repeats them", texts,
                "Move columns that belong together (product name, category, brand) to a table with one row for each product, "
                "and keep only its key here.")
    undated = [f"{n}[{c['name']}]" for n in of("fact") + flat for c in shown(tables[n]) if c["dataType"].startswith("date")
               and not dated(n)]
    if dates:
        add("warn", "date column(s) in fact tables that have no active link to the date table: its filters do not reach them", undated,
            "relationship(action='create', from_table, from_column, to_table, to_column).")
    else:
        add("info", "date column(s), but the model has no date table",
            undated + [f"{n}[{c['name']}]" for n in chained for c in shown(tables[n]) if c["dataType"].startswith("date")],
            "table(action='date', relate_to=['Table[Date]']) makes one and links it.")
    add("info", "inactive link(s): only measures that ask for them with USERELATIONSHIP use them",
        [_text(k) for k in links if not k["active"]],
        "Fine for a second date (order and ship date). Otherwise make it active or delete it.")
    if len(tables) > 1:
        add("warn" if not links else "info", "table(s) without any link: filters do not reach them, so their numbers do not change",
            [n for n in alone if n not in flat or len(alone) > 1],
            "relationship(action='suggest') finds keys that fit. A table that only feeds a slicer or a parameter is fine without.")

    warns = [f for f in out if f["severity"] == "warn"]
    if not of("fact"):
        verdict = ("one flat table, not a star schema" if flat and len(alone) == 1 and not links else
                   "no star schema yet: no table is linked to a table that describes it" if alone or links else "no data tables found")
        if verdict.startswith("one flat") and not warns:
            verdict += "; fine for a model this small"
    elif warns:
        verdict = "partly a star schema: see the warnings"
    elif chained:
        verdict = f"mostly a star schema, but the part of {', '.join(chained)} is not clear"
    else:
        verdict = "a star schema" + (", with small things that could be tidier" if out else "")
    return {"verdict": verdict,
            "tables": {k: v for k, v in {"facts (what happened)": of("fact"), "dimensions (who, what, where)": of("dimension"),
                                         "date": of("date"), "only measures": of("measures"), "not linked": of("unlinked"),
                                         "unclear": of("unclear")}.items() if v},
            "links": [_text(k) + f" ({k['kind']}{'' if k['active'] else ', inactive'}{', both directions' if k['both'] else ''})" for k in links],
            "findings": out}


def lost_rows(conn: Any, links: list[dict], seconds: float = CHECK_SECONDS) -> tuple[list[str], list[str]]:
    """(links whose fact rows have a key that the describing table does not know, links not checked). Those rows end up
    under '(Blank)' in every visual."""
    from . import tom
    found, skipped, end = [], [], time.time() + seconds
    for k in links:
        if k["kind"] != "*:1" or not k["active"]:
            continue
        if time.time() > end:
            skipped.append(_text(k))
            continue
        many, one = f"{tom.q(k['from'])}{tom.b(k['fromColumn'])}", f"{tom.q(k['to'])}{tom.b(k['toColumn'])}"
        try:
            n = conn.query(f'EVALUATE ROW("n", CALCULATE(COUNTROWS({tom.q(k["from"])}), ISBLANK({one})))', max_rows=1)["rows"][0][0]
            if n:
                keys = [r[0] for r in conn.query(f"EVALUATE TOPN(5, EXCEPT(DISTINCT({many}), DISTINCT({one})))", max_rows=5)["rows"]]
                found.append(f"{_text(k)}: {int(n):,} rows" + (f", e.g. {', '.join('(empty)' if x is None else str(x) for x in keys)}" if keys else ""))
        except Exception as e:   # noqa: BLE001  one link that cannot be asked does not stop the others
            skipped.append(f"{_text(k)}: {str(e)[:120]}")
    return found, skipped


def check(conn: Any, model_dir: Optional[Path]) -> dict:
    model = live_objects(conn) if conn is not None else file_objects(model_dir)
    out = {"source": "open model" if conn is not None else "model files", **analyse(model)}
    if conn is None:
        out["notChecked"] = "Rows whose key is missing in the linked table: open the report for that."
    else:
        found, skipped = lost_rows(conn, _links(model))
        if found:
            out["findings"].append({"severity": "warn", "category": "star schema", "issue": f"{len(found)} link(s) with rows that have no match: "
                                    "they show up under (Blank)", "detail": found,
                                    "fix": "Add the missing keys to the describing table, or correct them at the source."})
            if out["verdict"].startswith("a star schema"):
                out["verdict"] = "a star schema, but some rows have no match"
        if skipped:
            out["notChecked"] = f"Rows without a match, for: {'; '.join(skipped)}"
    out["findings"].sort(key=lambda f: {"warn": 0, "info": 1}[f["severity"]])
    return out
