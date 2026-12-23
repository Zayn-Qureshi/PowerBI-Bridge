"""Why a visual is slow: its query is taken apart, each part is timed, and the DAX of the part that costs the time is
read for the usual causes. Used by performance_audit."""
from __future__ import annotations

import re
import time
from typing import Any, Iterator, Optional

from . import tom
from .datacheck import visual_query

SLOW_MS = 300       # a query below this is not worth explaining
MANY_ROWS = 10_000  # going row by row through fewer rows costs nothing worth mentioning
ITERATORS = {"SUMX", "AVERAGEX", "MINX", "MAXX", "COUNTX", "COUNTAX", "PRODUCTX", "RANKX", "CONCATENATEX", "FILTER",
             "ADDCOLUMNS", "SELECTCOLUMNS", "MEDIANX", "STDEVX.P", "STDEVX.S", "VARX.P", "VARX.S", "PERCENTILEX.INC",
             "PERCENTILEX.EXC", "TOPN", "GENERATE"}


# ================================================================ reading DAX

def bare_dax(dax: str) -> str:
    """The DAX without its comments and with every text emptied, so neither is mistaken for code."""
    return re.sub(r"\"(?:[^\"]|\"\")*\"|'(?:[^']|'')*'|/\*.*?\*/|(?://|--)[^\n]*",
                  lambda m: '""' if m[0][0] == '"' else m[0] if m[0][0] == "'" else " ", dax, flags=re.S)


def calls(dax: str) -> Iterator[tuple[str, list[str]]]:
    """Every function call in bare DAX, outer ones first: (NAME, [argument, ...])."""
    names = [(m.start(), m.end()) for m in re.finditer(r"'(?:[^']|'')*'|\[[^\]]*\]", dax)]
    for m in re.finditer(r"\b([A-Za-z][A-Za-z0-9.]*)\s*\(", dax):
        if any(a <= m.start() < b for a, b in names):   # part of a table or column name
            continue
        depth, args, at, i = 1, [], m.end(), m.end()
        while i < len(dax) and depth:
            ch = dax[i]
            if ch in "'[":
                end = dax.find("'" if ch == "'" else "]", i + 1)
                i = len(dax) if end < 0 else end
            elif ch in "({":
                depth += 1
            elif ch in ")}":
                depth -= 1
            if (ch == "," and depth == 1) or not depth:
                args.append(dax[at:i].strip())
                at = i + 1
            i += 1
        yield m[1].upper(), args


def measure_refs(dax: str, measures: dict[str, dict]) -> list[str]:
    """The measures (lower-case names, keys of `measures`) that bare DAX uses. Table[Name] is a measure only when
    that table is the measure's own; otherwise it is a column with the same name."""
    out = []
    for m in re.finditer(r"('(?:[^']|'')*'|\b\w+)?\s*\[([^\]]+)\]", dax):
        info = measures.get(m[2].lower())
        table = (m[1] or "").strip("'").replace("''", "'").lower()
        if info and (not table or table == info["table"].lower()) and m[2].lower() not in out:
            out.append(m[2].lower())
    return out


def dax_reasons(dax: str, rows: dict[str, int], measures: dict[str, dict]) -> list[dict]:
    """The usual causes of slow DAX found in a formula: [{'issue', 'fix'}]. rows: {table (lower case): row count}."""
    text = bare_dax(dax)
    out: list[dict] = []

    def add(issue: str, fix: str) -> None:
        if issue not in [x["issue"] for x in out]:
            out.append({"issue": issue, "fix": fix})

    def whole_table(arg: str) -> Optional[tuple[str, int]]:
        if not re.fullmatch(r"'(?:[^']|'')+'|\w+", arg):
            return None
        name = arg.strip("'").replace("''", "'")
        n = rows.get(name.lower(), 0)
        return (name, n) if n >= MANY_ROWS else None

    for name, args in calls(text):
        table = whole_table(args[0]) if args else None
        if name in ("CALCULATE", "CALCULATETABLE"):
            for a in args[1:]:
                inner = next(calls(a), None) if re.match(r"FILTER\s*\(", a, re.I) else None
                t = whole_table(inner[1][0]) if inner and inner[1] else None
                if t and not measure_refs(" , ".join(inner[1][1:]), measures):   # a measure needs the FILTER
                    add(f"FILTER goes through all {t[1]:,} rows of {t[0]}",
                        f"Filter the column instead of the table: CALCULATE(..., KEEPFILTERS({t[0]}[Column] = value)).")
        if name in ITERATORS and table:
            rest = " , ".join(args[1:])
            used = measure_refs(rest, measures)
            if used:
                add(f"{name} works out {', '.join('[' + measures[u]['name'] + ']' for u in used[:3])} again for each of "
                    f"the {table[1]:,} rows of {table[0]}",
                    f"Go through fewer rows (VALUES({table[0]}[Column]) or SUMMARIZE), or use the columns directly "
                    "instead of a measure.")
            if any(n in ITERATORS and a and (whole_table(a[0]) or re.match(r"FILTER\s*\(", a[0], re.I)) for n, a in calls(rest)):
                add(f"{name} goes through {table[0]} and, for each of its {table[1]:,} rows, through a table again",
                    "Work the inner value out once: a variable before the loop, a calculated column, or a relationship.")
        if name in ("CROSSJOIN", "GENERATESERIES"):
            add(f"{name} builds a large table while the visual loads", "Keep that table small, or store it in the model.")
        if name == "DISTINCTCOUNT":
            add("DISTINCTCOUNT is costly on a column with many different values",
                "Count the rows of a table that has each value once (COUNTROWS), if the model has one.")
        if name in ("IFERROR", "ISERROR"):
            add(f"{name} makes the engine work row by row", "Use DIVIDE for divisions, or test for the bad value itself.")
        if name == "FORMAT":
            add("FORMAT turns every number into text", "Give the measure a number format instead (measure, action number_format).")
    return out


# ================================================================ timing the parts

def _cold(c: tom.Connection, dax: str) -> float:
    """Milliseconds with an empty cache: the better of two runs, as a single short one can be off by half."""
    best = None
    for _ in range(2):
        tom.clear_cache(c)
        ms = float(c.query(dax, max_rows=1)["ms"] or 0)
        best = ms if best is None else min(best, ms)
        if ms > 2000:   # long enough to be exact enough
            break
    return best or 0


def explain(c: tom.Connection, fields: list[dict], filters: list[str], measures: dict[str, dict],
            rows_of: Any, until: float) -> Optional[dict]:
    """Where the time of one visual's query goes: {'fullMs', 'parts', 'why': [...], 'fix': [...]}, or None when it is
    not slow. measures: {name (lower case): {'name', 'table', 'expression'}}; rows_of(table) -> row count;
    until: time.time() at which no new timing is started."""
    groups = [f for f in fields if f["kind"] == "group"]
    values = [f for f in fields if f["kind"] == "value"]
    query = visual_query(fields, filters)
    if not query:
        return None
    full = _cold(c, query)
    if full < SLOW_MS:
        return None
    out: dict[str, Any] = {"fullMs": round(full), "parts": [], "why": [], "fix": []}

    def timed(label: str, dax: Optional[str]) -> Optional[float]:
        if not dax or time.time() > until:
            out["note"] = "Not every part was timed (time limit)."
            return None
        ms = full if dax == query else _cold(c, dax)
        out["parts"].append({"part": label, "ms": round(ms)})
        return ms

    base = None
    if groups and values and len({f["tables"][0] for f in groups}) == 1:   # several tables would be combined in full
        base = timed("rows and labels, without the values", visual_query(groups, filters))
    alone = []
    for f in values[:12]:
        ms = timed(f["name"], visual_query(groups + [f], filters))
        if ms is not None:
            alone.append((ms - min(base or 0, ms), ms, f))
    alone.sort(key=lambda x: -x[0])
    if base is not None and base >= full * 0.5:
        out["why"].append(f"listing the rows ({', '.join(f['name'] for f in groups)}) alone takes {base:.0f} of {full:.0f} ms")
        out["fix"].append("Show fewer rows: a filter, Top N, or a less detailed column.")
        return out
    if not alone:
        return out
    shared = len(alone) > 1 and alone[0][0] < full * 0.5
    if shared:
        out["why"].append("the time is spread over the values, slowest first: "
                          + ", ".join(f"{f['name']} {ms:.0f} ms" for _n, ms, f in alone[:5]))
        out["fix"].append("Show fewer values in this visual, or split it.")
    net, ms, f = alone[0]
    if len(alone) > 1 and not shared:
        out["why"].append(f"{f['name']} is the slowest value: " + (f"{ms:.0f} of {full:.0f} ms" if ms < full else
                          "on its own it takes as long as the whole visual"))
    if groups:
        total = timed(f"{f['name']}, only the total", visual_query([f], filters))
        if total is not None and total < ms * 0.3:
            out["why"].append(f"its total alone takes {total:.0f} ms: the time comes from working it out for every "
                              + " and ".join(g["name"] for g in groups[:3]))

    # the measure itself, or one that it uses
    m = re.fullmatch(r"(?:'(?:[^']|'')*'|\w+)\[(.+)\]", f["dax"])
    name = m[1].replace("]]", "]").lower() if m else ""
    seen: set[str] = set()
    while name in measures and name not in seen:
        seen.add(name)
        worst = None
        for ref in measure_refs(bare_dax(measures[name]["expression"]), measures):
            r = measures[ref]
            if ref in seen or len(seen) > 4:
                continue
            t = timed(f"[{r['name']}] (used by [{measures[name]['name']}])",
                      visual_query(groups + [{"kind": "value", "dax": f"{tom.q(r['table'])}{tom.b(r['name'])}"}], filters))
            # the time for listing the rows is in both: it says nothing about the measures
            if t is not None and t - (base or 0) >= (ms - (base or 0)) * 0.5 and (worst is None or t > worst[1]):
                worst = (ref, t)
        if worst is None:
            break
        out["why"].append(f"[{measures[name]['name']}] spends its time in [{measures[worst[0]]['name']}]"
                          + (f" ({worst[1]:.0f} ms)" if worst[1] <= full else ""))
        name, ms = worst
    level, read = [name] if name in measures else [], set(seen) - {name}
    causes = 0
    while level and not causes:   # the measure that costs the time; when its DAX looks fine, the ones it uses
        for n in level:
            text = bare_dax(measures[n]["expression"])
            used = {t.strip("'").replace("''", "'").lower() for t in re.findall(r"'(?:[^']|'')+'|\b[A-Za-z_]\w*", text)}
            for r in dax_reasons(measures[n]["expression"], {t: rows_of(t) for t in used}, measures):
                out["why"].append(f"likely cause in the DAX of [{measures[n]['name']}]: {r['issue']}")
                out["fix"].append(r["fix"])
                causes += 1
        read |= set(level)
        level = list(dict.fromkeys(r for n in level for r in measure_refs(bare_dax(measures[n]["expression"]), measures) if r not in read))
    if any(p["ms"] > full * 1.5 for p in out["parts"]):   # a part cannot take longer than the whole
        out["note"] = " ".join(filter(None, [out.get("note"), "The timings were unsteady (a busy computer?): the order of "
                                             "the parts can be wrong. Run it again when the computer is quiet."]))
    if not out["fix"]:
        out["fix"].append("No usual cause was found in the DAX. Try it with fewer rows or filters, or store the result "
                          "in the model (a summary table).")
    return out
