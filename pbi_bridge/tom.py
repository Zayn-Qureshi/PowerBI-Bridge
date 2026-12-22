"""Live access to the semantic model running inside Power BI Desktop (local Analysis Services).

Uses Microsoft's Tabular Object Model (TOM) and ADOMD.NET client libraries through pythonnet.
The DLLs go in ../lib: get_libs.py downloads them from nuget.org.
"""

from __future__ import annotations

import json
import re
import sys
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator, Optional

from . import settings
from .paths import LIB_DIR
_LOADED = False
T: Any = None        # Microsoft.AnalysisServices.Tabular
A: Any = None        # Microsoft.AnalysisServices.AdomdClient
System: Any = None


class ModelError(Exception):
    pass


# seconds a DAX query may run before the engine cancels it: below the tools' own deadlines (lane.DEADLINES),
# so a slow query ends with a clear engine error instead of the call being given up
QUERY_TIMEOUT = 280


_TOUCH = "PBIBridge_unsaved"
# set by the server: port -> Power BI Desktop's own "unsaved changes" flag (None when it cannot be read)
DESKTOP_DIRTY: Optional[Callable[[int], Optional[bool]]] = None


def mark_unsaved(model: Any, port: Optional[int] = None) -> None:
    """Make Power BI Desktop know it has unsaved changes. Desktop does not count changes made through the engine
    (measures created, changed or deleted) as unsaved, so its save then writes nothing and a later reload or
    reopen brings back what was deleted. A model annotation added does count, once Desktop has processed it (it
    handles engine changes with a delay: removed again at once, the two cancel out). So: add it, wait until
    Desktop reports unsaved changes, remove it; nothing is left behind. Skipped when Desktop already has unsaved
    changes. Best effort: never fails the change it follows."""
    def dirty() -> Optional[bool]:
        try:
            return DESKTOP_DIRTY(port) if (DESKTOP_DIRTY and port) else None
        except Exception:
            return None
    try:
        known = dirty()
        if known is True:
            return
        a = T.Annotation()
        a.Name = _TOUCH
        a.Value = "1"
        model.Annotations.Add(a)
        model.SaveChanges()
        if known is None:   # the flag cannot be read here: a gap that was measured to be enough
            time.sleep(1.0)
        else:
            end = time.time() + 3.0
            while time.time() < end:
                time.sleep(0.25)
                if dirty() is True:
                    break
        model.Annotations.Remove(_TOUCH)
        model.SaveChanges()
    except Exception:
        try:
            if model.Annotations.Contains(_TOUCH):
                model.Annotations.Remove(_TOUCH)
                model.SaveChanges()
        except Exception:
            pass


class NotConnected(ModelError):
    """Desktop (or this report) is gone: the user has to reconnect."""


# Messages of errors where the engine is still there but the link hiccuped: worth retrying.
_TRANSIENT = ("forcibly closed", "transport", "timed out", "timeout", "connection was closed", "connection is not open",
              "existing connection", "socket", "unable to read data", "pipe", "the peer", "server is busy",
              "operation was cancelled", "connection reset")
RETRY_DELAYS = (0.5, 1.0, 2.0)
# a query, after any comments
_READS = re.compile(r"(\s|--[^\n]*(\n|$)|//[^\n]*(\n|$)|/\*.*?\*/)*(EVALUATE|DEFINE|SELECT|WITH)\b", re.I | re.S)


def is_transient(e: BaseException) -> bool:
    m = str(e).lower()
    return any(t in m for t in _TRANSIENT)


def port_alive(port: int, timeout: float = 1.0) -> bool:
    import socket
    for host in ("127.0.0.1", "::1"):
        try:
            with socket.create_connection((host, port), timeout=timeout):
                return True
        except OSError:
            continue
    return False


def load_clr() -> None:
    global T, A, System, _LOADED
    if _LOADED:
        return
    if sys.platform != "win32":
        raise ModelError("Live model access needs Windows (Power BI Desktop).")
    if not (LIB_DIR.is_dir() and any(LIB_DIR.glob("*.dll"))):
        raise ModelError(f"Analysis Services client libraries missing in {LIB_DIR}. Run python get_libs.py.")
    from pythonnet import load

    try:
        load("netfx")
    except RuntimeError:
        pass
    import clr

    sys.path.append(str(LIB_DIR))
    import System as _System

    def _resolve(sender, args):
        name = args.Name.split(",")[0] + ".dll"
        p = LIB_DIR / name
        if p.is_file():
            return _System.Reflection.Assembly.LoadFrom(str(p))
        return None

    _System.AppDomain.CurrentDomain.AssemblyResolve += _System.ResolveEventHandler(_resolve)
    for dll in ("Microsoft.AnalysisServices.Core.dll", "Microsoft.AnalysisServices.dll",
                "Microsoft.AnalysisServices.Tabular.dll", "Microsoft.AnalysisServices.AdomdClient.dll"):
        p = LIB_DIR / dll
        if not p.is_file():
            continue
        clr.AddReference(str(p))
    import Microsoft.AnalysisServices.AdomdClient as _A
    import Microsoft.AnalysisServices.Tabular as _T

    T, A, System = _T, _A, _System
    _LOADED = True


class Connection:
    def __init__(self, port: int, label: str = ""):
        self.port = int(port)
        self.label = label

    @property
    def conn_str(self) -> str:
        return f"Data Source=localhost:{self.port}"

    def _gone(self) -> NotConnected:
        return NotConnected(f"NOT_CONNECTED: '{self.label or self.port}' is no longer open on port {self.port} "
                            "(Desktop was closed or restarted). Call status() or connect().")

    @contextmanager
    def server(self) -> Iterator[Any]:
        load_clr()
        srv = None
        # Retrying the connect step is always safe: nothing has been sent to the model yet.
        for delay in (*RETRY_DELAYS, None):
            if not port_alive(self.port):
                raise self._gone()
            srv = T.Server()
            try:
                srv.Connect(self.conn_str)
                break
            except Exception as e:
                if delay is None or not (is_transient(e) or port_alive(self.port)):
                    raise ModelError(f"Could not connect to Power BI Desktop on port {self.port}: {_net_error(e)}")
                time.sleep(delay)
        try:
            yield srv
        finally:
            try:
                srv.Disconnect()
            except Exception:
                pass

    @contextmanager
    def model(self) -> Iterator[tuple[Any, Any]]:
        with self.server() as srv:
            if srv.Databases.Count == 0:
                raise ModelError("No model loaded in this Power BI Desktop instance (the report may be empty).")
            db = srv.Databases[0]
            yield db, db.Model

    def save(self, model: Any) -> None:
        try:
            model.SaveChanges()
            mark_unsaved(model, self.port)
        except Exception as e:
            try:
                model.UndoLocalChanges()
            except Exception:
                pass
            if is_transient(e):   # never retried: the change may or may not have been applied
                raise ModelError(f"CONNECTION_LOST_DURING_SAVE: {_net_error(e)}. The change may or may not have been "
                                 "applied: check with describe_model before repeating it.")
            raise ModelError(_net_error(e))

    def query(self, dax: str, max_rows: int = 500, roles: Optional[str] = None,
              effective_user: Optional[str] = None) -> dict:
        load_clr()
        cs = self.conn_str
        if roles:
            cs += f";Roles={roles}"
        if effective_user:
            cs += f";EffectiveUserName={effective_user}"
        for delay in (*RETRY_DELAYS, None):   # queries only read, so retrying is safe
            try:
                return self._query_once(cs, dax, max_rows)
            except ModelError as e:
                if delay is None or not is_transient(e):
                    raise
                if not port_alive(self.port):
                    raise self._gone()
                time.sleep(delay)

    def _query_once(self, cs: str, dax: str, max_rows: int) -> dict:
        if not port_alive(self.port):
            raise self._gone()
        if not _READS.match(dax):   # the engine also runs commands sent as a query: a change with no undo point
            if settings.safe_mode():
                raise ModelError("SAFE_MODE: PowerBI-Bridge is in safe mode (read-only): only queries that start with "
                                 "EVALUATE, DEFINE or SELECT are allowed.")
            raise ModelError("BAD_QUERY: a query starts with EVALUATE, DEFINE or SELECT. Commands that change the "
                             "model go through model(action='tmsl'), which can be undone.")
        conn = A.AdomdConnection(cs)
        started = time.perf_counter()
        try:
            conn.Open()
            cmd = conn.CreateCommand()
            cmd.CommandText = dax
            cmd.CommandTimeout = QUERY_TIMEOUT   # the engine cancels a runaway query itself
            reader = cmd.ExecuteReader()
            cols = [str(reader.GetName(i)) for i in range(reader.FieldCount)]
            rows, total = [], 0
            while reader.Read():
                total += 1
                if len(rows) < max_rows:
                    rows.append([_py(reader.GetValue(i)) for i in range(reader.FieldCount)])
            reader.Close()
        except Exception as e:
            raise ModelError(_net_error(e))
        finally:
            try:
                conn.Close()
            except Exception:
                pass
        return {"columns": cols, "rows": rows, "rowCount": total, "truncated": total > len(rows),
                "ms": round((time.perf_counter() - started) * 1000, 1)}


def _net_error(e: Exception) -> str:
    """The .NET error message without its stack trace."""
    def clean(x: object) -> str:
        return str(x).split("\n   at ")[0].split("\r\n   at ")[0].strip()
    msg = clean(e)
    inner = getattr(e, "InnerException", None)
    if inner is not None:
        msg += f" | {clean(inner)}"
    if "at least one table" in msg:
        msg += " (this report has no data yet: add a table first, e.g. create_import_table or create_calculated_table)"
    return msg


def _py(v: Any) -> Any:
    if v is None:
        return None
    tn = type(v).__name__
    if tn == "DBNull":
        return None
    if isinstance(v, (bool, int, float, str)):
        return v
    if tn == "Decimal":
        return float(str(v))
    if tn == "DateTime":
        return v.ToString("yyyy-MM-ddTHH:mm:ss")
    return str(v)


# ---------------------------------------------------------------- TOM helpers


def _get(obj: Any, name: str) -> Any:
    """Read a property even when pythonnet hands back the base type (e.g. Relationship, PartitionSource)."""
    try:
        return getattr(obj, name)
    except AttributeError:
        prop = obj.GetType().GetProperty(name)
        if prop is None:
            return None
        return prop.GetValue(obj, None)


def _set(obj: Any, name: str, value: Any) -> None:
    try:
        setattr(obj, name, value)
    except (AttributeError, TypeError):
        prop = obj.GetType().GetProperty(name)
        if prop is None:
            raise ModelError(f"{obj.GetType().Name} has no property {name}")
        prop.SetValue(obj, value, None)


DATA_TYPES = {
    "string": "String", "text": "String", "int64": "Int64", "integer": "Int64", "int": "Int64",
    "double": "Double", "number": "Double", "decimal": "Decimal", "currency": "Decimal",
    "datetime": "DateTime", "date": "DateTime", "boolean": "Boolean", "bool": "Boolean",
}


def _enum(enum_type: Any, name: str) -> Any:
    return getattr(enum_type, name)


def find_table(model: Any, name: str) -> Any:
    t = model.Tables.Find(name)
    if t is None:
        for tt in model.Tables:
            if str(tt.Name).lower() == name.lower():
                return tt
        raise ModelError(f"Table not found: {name!r}. Tables: {[str(x.Name) for x in model.Tables]}")
    return t


def _find(collection: Any, name: str, what: str) -> Any:
    o = collection.Find(name)
    if o is None:
        for x in collection:
            if str(x.Name).lower() == name.lower():
                return x
        raise ModelError(f"{what} not found: {name!r}")
    return o


def find_measure(model: Any, name: str, table: Optional[str] = None) -> Any:
    tables = [find_table(model, table)] if table else list(model.Tables)
    for t in tables:
        m = t.Measures.Find(name)
        if m is not None:
            return m
        for mm in t.Measures:
            if str(mm.Name).lower() == name.lower():
                return mm
    raise ModelError(f"Measure not found: {name!r}")


def partition_source(p: Any) -> dict:
    src = p.Source
    kind = str(p.SourceType)
    out = {"name": str(p.Name), "sourceType": kind, "mode": str(p.Mode)}
    expr = _get(src, "Expression") if src is not None else None
    if expr is not None:
        out["expression"] = str(expr)
    try:
        if p.RefreshedTime is not None:
            out["refreshed"] = p.RefreshedTime.ToString("yyyy-MM-ddTHH:mm:ss")
    except Exception:
        pass
    return out


# ---------------------------------------------------------------- read


def describe(conn: Connection, include_expressions: bool = True, table: Optional[str] = None) -> dict:
    with conn.model() as (db, model):
        tables = []
        for t in model.Tables:
            if table and str(t.Name).lower() != table.lower():
                continue
            cols = []
            for c in t.Columns:
                if str(c.Type) == "RowNumber":
                    continue
                cd = {"name": str(c.Name), "dataType": str(c.DataType), "type": str(c.Type)}
                if c.IsHidden:
                    cd["hidden"] = True
                if str(c.Type) == "Calculated" and include_expressions:
                    cd["expression"] = str(c.Expression)
                if c.FormatString:
                    cd["format"] = str(c.FormatString)
                if c.SortByColumn is not None:
                    cd["sortBy"] = str(c.SortByColumn.Name)
                if str(c.SummarizeBy) not in ("Default",):
                    cd["summarizeBy"] = str(c.SummarizeBy)
                cols.append(cd)
            measures = []
            for m in t.Measures:
                md = {"name": str(m.Name)}
                if include_expressions:
                    md["expression"] = str(m.Expression)
                if m.FormatString:
                    md["format"] = str(m.FormatString)
                if m.DisplayFolder:
                    md["folder"] = str(m.DisplayFolder)
                if m.IsHidden:
                    md["hidden"] = True
                measures.append(md)
            td = {"name": str(t.Name), "columns": cols, "measures": measures}
            if t.IsHidden:
                td["hidden"] = True
            if t.CalculationGroup is not None:
                td["calculationItems"] = [{"name": str(i.Name), "expression": str(i.Expression)} for i in t.CalculationGroup.CalculationItems]
            if include_expressions:
                td["partitions"] = [partition_source(p) for p in t.Partitions]
            hier = [{"name": str(h.Name), "levels": [str(lv.Column.Name) for lv in sorted(h.Levels, key=lambda x: x.Ordinal)]} for h in t.Hierarchies]
            if hier:
                td["hierarchies"] = hier
            tables.append(td)
        rels = [relationship_info(r) for r in model.Relationships]
        out = {"database": str(db.Name), "compatibilityLevel": int(db.CompatibilityLevel), "tables": tables,
               "relationships": rels if not table else [r for r in rels if table.lower() in (r["fromTable"].lower(), r["toTable"].lower())]}
        if not table:
            out["roles"] = [{"name": str(r.Name), "permission": str(r.ModelPermission),
                             "filters": {str(tp.Table.Name): str(tp.FilterExpression) for tp in r.TablePermissions if tp.FilterExpression}}
                            for r in model.Roles]
            out["expressions"] = [{"name": str(e.Name), "kind": str(e.Kind), **({"expression": str(e.Expression)} if include_expressions else {})}
                                  for e in model.Expressions]
        return out


def measure_info(conn: Connection) -> list[dict]:
    """Every measure with what the report review looks at. dataType is the engine's own (e.g. String, Int64)."""
    out = []
    with conn.model() as (_db, model):
        for t in model.Tables:
            for m in t.Measures:
                out.append({"table": str(t.Name), "name": str(m.Name), "description": str(m.Description or ""),
                            "format": bool(m.FormatString) or getattr(m, "FormatStringDefinition", None) is not None,
                            "hidden": bool(m.IsHidden) or bool(t.IsHidden), "expression": str(m.Expression or ""),
                            "dataType": str(m.DataType)})
    return out


def relationship_info(r: Any) -> dict:
    fc, tc = _get(r, "FromColumn"), _get(r, "ToColumn")
    return {
        "name": str(r.Name),
        "fromTable": str(_get(r, "FromTable").Name), "fromColumn": str(fc.Name) if fc is not None else None,
        "toTable": str(_get(r, "ToTable").Name), "toColumn": str(tc.Name) if tc is not None else None,
        "cardinality": f"{_get(r, 'FromCardinality')}:{_get(r, 'ToCardinality')}".replace("Many", "*").replace("One", "1"),
        "crossFilter": str(_get(r, "CrossFilteringBehavior")), "active": bool(_get(r, "IsActive")),
    }


def field_resolver(conn: Connection):
    """Builds a cached (table, name) -> info resolver from the live model, for the report engine."""
    cache: dict = {}

    def build():
        with conn.model() as (_db, model):
            d = {}
            names = {}
            for t in model.Tables:
                tl = str(t.Name)
                entries = {}
                for c in t.Columns:
                    if str(c.Type) == "RowNumber":   # the hidden internal row-number column
                        continue
                    entries[str(c.Name).lower()] = {"kind": "column", "dataType": str(c.DataType).lower(), "table": tl, "name": str(c.Name)}
                for m in t.Measures:
                    entries[str(m.Name).lower()] = {"kind": "measure", "dataType": None, "table": tl, "name": str(m.Name)}
                d[tl.lower()] = entries
                names[tl.lower()] = tl
            cache["names"] = names
            return d

    def resolve(table: str, name: str):
        if "d" not in cache:
            cache["d"] = build()
        return cache["d"].get(table.lower(), {}).get(name.lower())

    def known() -> dict[str, tuple[str, dict[str, str]]]:
        """{table lower: (table name, {field lower: field name})}: every table and field of the live model."""
        if "d" not in cache:
            cache["d"] = build()
        return {tl: (cache["names"][tl], {k: e["name"] for k, e in entries.items()})
                for tl, entries in cache["d"].items()}

    resolve.known = known
    return resolve


def structure(conn: Connection) -> frozenset:
    """Names of every model object (tables, columns, measures, hierarchies, partitions, calculation items,
    relationships, roles, expressions, perspectives). Desktop's file reload fails once objects were added or removed
    outside Desktop since it loaded the files, so this is compared before reloading."""
    out = set()
    with conn.model() as (_db, model):
        for t in model.Tables:
            tn = str(t.Name)
            out.add(("table", tn))
            for c in t.Columns:
                out.add(("column", tn, str(c.Name)))
            for m in t.Measures:
                out.add(("measure", tn, str(m.Name)))
            for h in t.Hierarchies:
                out.add(("hierarchy", tn, str(h.Name)))
            for pt in t.Partitions:
                out.add(("partition", tn, str(pt.Name)))
            cg = getattr(t, "CalculationGroup", None)
            if cg is not None:
                for ci in cg.CalculationItems:
                    out.add(("calcitem", tn, str(ci.Name)))
        for r in model.Relationships:
            out.add(("relationship", str(r.Name)))
        for r in model.Roles:
            out.add(("role", str(r.Name)))
        for e in model.Expressions:
            out.add(("expression", str(e.Name)))
        for pp in model.Perspectives:
            out.add(("perspective", str(pp.Name)))
    return frozenset(out)


def snapshot(conn: Connection, folder: Path, label: str) -> str:
    load_clr()
    folder.mkdir(parents=True, exist_ok=True)
    with conn.server() as srv:
        db = srv.Databases[0]
        text = str(T.JsonSerializer.SerializeDatabase(db))
    name = time.strftime("%Y%m%d-%H%M%S") + f"_{label[:40]}.bim"
    (folder / name).write_text(text, encoding="utf-8")
    snaps = sorted(folder.glob("*.bim"))
    for old in snaps[:-40]:
        old.unlink(missing_ok=True)
    return str(folder / name)


# ---------------------------------------------------------------- write


def upsert_measure(conn: Connection, table: str, name: str, expression: str, format_string: Optional[str] = None,
                   display_folder: Optional[str] = None, description: Optional[str] = None,
                   hidden: Optional[bool] = None) -> str:
    with conn.model() as (_db, model):
        t = find_table(model, table)
        m = None
        try:
            m = find_measure(model, name)
            if str(m.Table.Name) != str(t.Name):
                raise ModelError(f"Measure {name!r} already exists in table {m.Table.Name!r}. Measure names must be unique.")
            action = "updated"
        except ModelError as e:
            if "already exists" in str(e):
                raise
            m = T.Measure()
            m.Name = name
            t.Measures.Add(m)
            action = "created"
        m.Expression = expression
        if format_string is not None:
            m.FormatString = format_string
        if display_folder is not None:
            m.DisplayFolder = display_folder
        if description is not None:
            m.Description = description
        if hidden is not None:
            m.IsHidden = hidden
        conn.save(model)
        return action


def upsert_calculated_column(conn: Connection, table: str, name: str, expression: str,
                             format_string: Optional[str] = None, data_type: Optional[str] = None) -> str:
    with conn.model() as (_db, model):
        t = find_table(model, table)
        c = t.Columns.Find(name)
        action = "updated"
        if c is None:
            c = T.CalculatedColumn()
            c.Name = name
            t.Columns.Add(c)
            action = "created"
        elif str(c.Type) != "Calculated":
            raise ModelError(f"{table}[{name}] is a data column, not a calculated column.")
        c.Expression = expression
        if format_string is not None:
            c.FormatString = format_string
        if data_type:
            c.DataType = _enum(T.DataType, DATA_TYPES.get(data_type.lower(), data_type))
        conn.save(model)
        return action


def _first_partition(table):
    """A table's first partition. Partitions[0] fails under pythonnet: the collection's indexer takes a name."""
    return next(iter(table.Partitions), None)


def create_calculated_table(conn: Connection, name: str, expression: str) -> str:
    with conn.model() as (_db, model):
        existing = model.Tables.Find(name)
        if existing is not None:
            p = _first_partition(existing)
            if str(p.SourceType) != "Calculated":
                raise ModelError(f"Table {name!r} exists and is not a calculated table.")
            _set(p.Source, "Expression", expression)
            conn.save(model)
            return "updated"
        t = T.Table()
        t.Name = name
        p = T.Partition()
        p.Name = name
        src = T.CalculatedPartitionSource()
        src.Expression = expression
        p.Source = src
        t.Partitions.Add(p)
        model.Tables.Add(t)
        conn.save(model)
        return "created"


def calculate_table(conn: Connection, name: str) -> Optional[str]:
    """Recalculate one calculated table so it holds data at once (a new or changed one is empty until then).
    Returns None when done, else the engine's message (the table itself is kept)."""
    try:
        with conn.model() as (_db, model):
            t = model.Tables.Find(name)
            if t is None:
                return f"table {name!r} not found"
            t.RequestRefresh(T.RefreshType.Calculate)
            conn.save(model)
        return None
    except Exception as e:   # noqa: BLE001
        return str(e).strip()[:400]


def create_import_table(conn: Connection, name: str, m_expression: str, columns: Optional[list[dict]] = None) -> str:
    with conn.model() as (_db, model):
        if model.Tables.Find(name) is not None:
            raise ModelError(f"Table {name!r} already exists. Use set_power_query to change its query.")
        t = T.Table()
        t.Name = name
        for col in columns or []:
            c = T.DataColumn()
            c.Name = col["name"]
            c.SourceColumn = col.get("source", col["name"])
            c.DataType = _enum(T.DataType, DATA_TYPES.get(str(col.get("type", "string")).lower(), "String"))
            t.Columns.Add(c)
        p = T.Partition()
        p.Name = name
        src = T.MPartitionSource()
        src.Expression = m_expression
        p.Source = src
        t.Partitions.Add(p)
        model.Tables.Add(t)
        conn.save(model)
        return "created"


def set_power_query(conn: Connection, table: str, m_expression: str) -> str:
    with conn.model() as (_db, model):
        t = find_table(model, table)
        p = _first_partition(t)
        if p is None:
            raise ModelError(f"{table} has no partition.")
        if str(p.SourceType) != "M":
            raise ModelError(f"{table} partition source is {p.SourceType}, not Power Query (M).")
        old = str(_get(p.Source, "Expression"))
        _set(p.Source, "Expression", m_expression)
        conn.save(model)
        return old


def upsert_expression(conn: Connection, name: str, m_expression: str, description: Optional[str] = None) -> str:
    """Shared queries and parameters (Model.Expressions)."""
    with conn.model() as (_db, model):
        e = model.Expressions.Find(name)
        action = "updated"
        if e is None:
            e = T.NamedExpression()
            e.Name = name
            e.Kind = T.ExpressionKind.M
            model.Expressions.Add(e)
            action = "created"
        e.Expression = m_expression
        if description is not None:
            e.Description = description
        conn.save(model)
        return action


def add_data_column(conn: Connection, table: str, name: str, data_type: str = "string",
                    source_column: Optional[str] = None) -> str:
    with conn.model() as (_db, model):
        t = find_table(model, table)
        if t.Columns.Find(name) is not None:
            raise ModelError(f"Column {table}[{name}] already exists.")
        c = T.DataColumn()
        c.Name = name
        c.SourceColumn = source_column or name
        c.DataType = _enum(T.DataType, DATA_TYPES.get(data_type.lower(), data_type))
        t.Columns.Add(c)
        conn.save(model)
        return "created"


def create_relationship(conn: Connection, from_table: str, from_column: str, to_table: str, to_column: str,
                        cardinality: str = "many-to-one", cross_filter: str = "single", active: bool = True) -> dict:
    with conn.model() as (_db, model):
        ft, tt = find_table(model, from_table), find_table(model, to_table)
        fc, tc = _find(ft.Columns, from_column, "Column"), _find(tt.Columns, to_column, "Column")
        r = T.SingleColumnRelationship()
        r.Name = str(uuid.uuid4())
        r.FromColumn, r.ToColumn = fc, tc
        card = cardinality.lower().replace(" ", "").replace("_", "-")
        mapping = {"many-to-one": ("Many", "One"), "*:1": ("Many", "One"), "one-to-one": ("One", "One"), "1:1": ("One", "One"),
                   "many-to-many": ("Many", "Many"), "*:*": ("Many", "Many"), "one-to-many": ("One", "Many"), "1:*": ("One", "Many")}
        if card not in mapping:
            raise ModelError("cardinality must be many-to-one, one-to-one, many-to-many or one-to-many")
        f, t_ = mapping[card]
        if (f, t_) == ("One", "Many"):
            r.FromColumn, r.ToColumn = tc, fc
            f, t_ = "Many", "One"
        r.FromCardinality = _enum(T.RelationshipEndCardinality, f)
        r.ToCardinality = _enum(T.RelationshipEndCardinality, t_)
        r.CrossFilteringBehavior = _enum(T.CrossFilteringBehavior, "BothDirections" if cross_filter.lower().startswith("b") else "OneDirection")
        r.IsActive = active
        model.Relationships.Add(r)
        conn.save(model)
        return relationship_info(r)


def update_relationship(conn: Connection, name_or_columns: str, active: Optional[bool] = None,
                        cross_filter: Optional[str] = None, delete: bool = False) -> dict | str:
    """name_or_columns: relationship name, or 'Sales[CustomerID] -> Customer[CustomerID]'."""
    with conn.model() as (_db, model):
        target = None
        for r in model.Relationships:
            info = relationship_info(r)
            label = f"{info['fromTable']}[{info['fromColumn']}] -> {info['toTable']}[{info['toColumn']}]"
            if name_or_columns in (info["name"], label) or name_or_columns.replace(" ", "").lower() == label.replace(" ", "").lower():
                target = r
                break
        if target is None:
            raise ModelError(f"Relationship not found: {name_or_columns!r}. Use describe_model to list them.")
        if delete:
            model.Relationships.Remove(target)
            conn.save(model)
            return "deleted"
        if active is not None:
            _set(target, "IsActive", active)
        if cross_filter:
            target.CrossFilteringBehavior = _enum(T.CrossFilteringBehavior, "BothDirections" if cross_filter.lower().startswith("b") else "OneDirection")
        conn.save(model)
        return relationship_info(target)


def create_hierarchy(conn: Connection, table: str, name: str, levels: list[str]) -> str:
    with conn.model() as (_db, model):
        t = find_table(model, table)
        if t.Hierarchies.Find(name) is not None:
            t.Hierarchies.Remove(t.Hierarchies.Find(name))
        h = T.Hierarchy()
        h.Name = name
        for i, col in enumerate(levels):
            lv = T.Level()
            lv.Name = col
            lv.Ordinal = i
            lv.Column = _find(t.Columns, col, "Column")
            h.Levels.Add(lv)
        t.Hierarchies.Add(h)
        conn.save(model)
        return "created"


def create_calculation_group(conn: Connection, name: str, items: list[dict], column_name: str = "Name",
                             precedence: int = 0) -> str:
    with conn.model() as (_db, model):
        if model.Tables.Find(name) is not None:
            raise ModelError(f"Table {name!r} already exists.")
        model.DiscourageImplicitMeasures = True
        t = T.Table()
        t.Name = name
        cg = T.CalculationGroup()
        cg.Precedence = precedence
        t.CalculationGroup = cg
        c = T.DataColumn()
        c.Name = column_name
        c.SourceColumn = "Name"
        c.DataType = T.DataType.String
        t.Columns.Add(c)
        for i, it in enumerate(items):
            ci = T.CalculationItem()
            ci.Name = it["name"]
            ci.Expression = it["expression"]
            ci.Ordinal = i
            if it.get("format"):
                fs = T.FormatStringDefinition()
                fs.Expression = it["format"]
                ci.FormatStringDefinition = fs
            cg.CalculationItems.Add(ci)
        p = T.Partition()
        p.Name = name
        p.Source = T.CalculationGroupSource()
        t.Partitions.Add(p)
        model.Tables.Add(t)
        conn.save(model)
        return "created"


def upsert_role(conn: Connection, name: str, table_filters: dict[str, str], permission: str = "Read") -> str:
    with conn.model() as (_db, model):
        r = model.Roles.Find(name)
        action = "updated"
        if r is None:
            r = T.ModelRole()
            r.Name = name
            model.Roles.Add(r)
            action = "created"
        r.ModelPermission = _enum(T.ModelPermission, permission)
        for tname, flt in table_filters.items():
            t = find_table(model, tname)
            tp = r.TablePermissions.Find(str(t.Name))
            if tp is None:
                tp = T.TablePermission()
                tp.Table = t
                r.TablePermissions.Add(tp)
            tp.FilterExpression = flt
        conn.save(model)
        return action


OBJECT_KINDS = ("table", "column", "measure", "hierarchy", "role", "expression", "relationship")


def resolve_object(model: Any, kind: str, name: str, table: Optional[str] = None) -> tuple[Any, Any]:
    """Returns (object, parent collection)."""
    kind = kind.lower()
    if kind == "table":
        t = find_table(model, name)
        return t, model.Tables
    if kind == "column":
        t = find_table(model, table or "")
        return _find(t.Columns, name, "Column"), t.Columns
    if kind == "measure":
        m = find_measure(model, name, table)
        return m, m.Table.Measures
    if kind == "hierarchy":
        t = find_table(model, table or "")
        return _find(t.Hierarchies, name, "Hierarchy"), t.Hierarchies
    if kind == "role":
        return _find(model.Roles, name, "Role"), model.Roles
    if kind == "expression":
        return _find(model.Expressions, name, "Expression"), model.Expressions
    if kind == "model":
        return model, None
    raise ModelError(f"kind must be one of {OBJECT_KINDS + ('model',)}")


def delete_object(conn: Connection, kind: str, name: str, table: Optional[str] = None) -> str:
    if kind.lower() == "relationship":
        return str(update_relationship(conn, name, delete=True))
    with conn.model() as (_db, model):
        obj, coll = resolve_object(model, kind, name, table)
        if coll is None:
            raise ModelError("Can't delete the model.")
        coll.Remove(obj)
        conn.save(model)
        return "deleted"


def set_property(conn: Connection, kind: str, name: str, prop: str, value: Any, table: Optional[str] = None) -> dict:
    """Set any scalar TOM property: Name, Description, FormatString, DisplayFolder, IsHidden, DataType,
    SummarizeBy, SortByColumn (give a column name), DataCategory, Expression, etc."""
    with conn.model() as (_db, model):
        obj, _ = resolve_object(model, kind, name, table)
        if not hasattr(obj, prop):
            raise ModelError(f"{kind} has no property {prop!r}.")
        current = getattr(obj, prop)
        old = _py(current) if not hasattr(current, "Name") else str(current.Name)
        if prop == "Name" and kind in ("measure", "column", "table"):
            new_name = str(value).strip()
            if not new_name:
                raise ModelError("INVALID_ARGUMENT: the new name must not be empty.")
            if new_name != old:
                clash = _name_clash(model, kind, obj, new_name)
                if clash:
                    raise ModelError(f"NAME_CONFLICT: {clash} already exists with the name {new_name!r}.")
            try:
                obj.RequestRename(new_name)   # renames and rewrites the DAX that refers to it
            except Exception:
                obj.Name = new_name
            conn.save(model)
            stale = _old_references(model, kind, table_name=str(obj.Table.Name) if kind != "table" else old,
                                    old=old)
            out = {"property": prop, "old": old, "new": str(obj.Name),
                   "table": str(obj.Table.Name) if kind != "table" else str(obj.Name)}
            if stale:
                out["stillReferenceOldName"] = stale
            return out
        if prop == "SortByColumn":
            obj.SortByColumn = _find(obj.Table.Columns, str(value), "Column") if value else None
        elif current is not None and isinstance(current, System.Enum):
            setattr(obj, prop, System.Enum.Parse(current.GetType(), str(value), True))
        elif prop == "DataType":
            obj.DataType = _enum(T.DataType, DATA_TYPES.get(str(value).lower(), str(value)))
        elif isinstance(current, bool) or (str(value).lower() in ("true", "false") and prop.startswith("Is")):
            setattr(obj, prop, value if isinstance(value, bool) else str(value).lower() == "true")
        elif isinstance(current, int) and not isinstance(current, bool):
            setattr(obj, prop, int(value))
        elif isinstance(current, float):
            setattr(obj, prop, float(value))
        else:
            setattr(obj, prop, value)
        conn.save(model)
        new = getattr(obj, prop)
        return {"property": prop, "old": old, "new": _py(new) if not hasattr(new, "Name") else str(new.Name)}


def _name_clash(model, kind: str, obj, new: str) -> Optional[str]:
    """What already has this name: measure and column names share one space per table, and measure names are
    unique across the model."""
    low = new.lower()
    if kind == "table":
        hit = next((t for t in model.Tables if str(t.Name).lower() == low and t != obj), None)
        return f"table {hit.Name}" if hit is not None else None
    for t in model.Tables:
        for m in t.Measures:
            if str(m.Name).lower() == low and m != obj:
                return f"measure {t.Name}[{m.Name}]"
        if t == obj.Table:
            for c in t.Columns:
                if str(c.Name).lower() == low and c != obj:
                    return f"column {t.Name}[{c.Name}]"
    if kind == "measure":   # a measure may not share a name with any column of the model either
        for t in model.Tables:
            for c in t.Columns:
                if str(c.Name).lower() == low and str(c.Type) != "RowNumber":
                    return f"column {t.Name}[{c.Name}]"
    return None


def _old_references(model, kind: str, table_name: str, old: str) -> list[str]:
    """DAX that still names the old name after a rename (the rename's own fix-up should leave none)."""
    import re as _re
    qt = _re.escape(table_name)
    if kind == "table":
        pat = _re.compile(r"(?<![\w\]])(?:'" + qt + r"'|" + qt + r")\s*\[", _re.I)
    elif kind == "measure":
        pat = _re.compile(r"\[" + _re.escape(old) + r"\]", _re.I)
    else:
        pat = _re.compile(r"(?:'" + qt + r"'|(?<![\w'])" + qt + r")\s*\[" + _re.escape(old) + r"\]", _re.I)
    out = []
    for t in model.Tables:
        for m in t.Measures:
            if pat.search(str(m.Expression or "")):
                out.append(f"measure {t.Name}[{m.Name}]")
        for c in t.Columns:
            if str(c.Type) == "Calculated" and pat.search(str(getattr(c, "Expression", "") or "")):
                out.append(f"column {t.Name}[{c.Name}]")
        for pt in t.Partitions:
            src = getattr(pt, "Source", None)
            if src is not None and "Calculated" in str(pt.SourceType) and pat.search(str(src.Expression or "")):
                out.append(f"calculated table {t.Name}")
    return out


def _fill_database(node: Any, db_name: str) -> Any:
    """TMSL names its database; Desktop's is a GUID. "current", "" or a missing name all mean the open model."""
    if isinstance(node, dict):
        out = {}
        for k, v in node.items():
            if k == "database" and isinstance(v, str) and v.strip().lower() in ("", "current", "model", "."):
                out[k] = db_name
            else:
                out[k] = _fill_database(v, db_name)
        if "object" in out and isinstance(out["object"], dict) and "database" not in out["object"]:
            out["object"] = {"database": db_name, **out["object"]}
        for key in ("objects",):
            if isinstance(out.get(key), list):
                out[key] = [({"database": db_name, **o} if isinstance(o, dict) and "database" not in o else o) for o in out[key]]
        return out
    if isinstance(node, list):
        return [_fill_database(v, db_name) for v in node]
    return node


def execute_tmsl(conn: Connection, tmsl: str) -> dict:
    cmd = json.loads(tmsl)
    with conn.server() as srv:
        if srv.Databases.Count:
            cmd = _fill_database(cmd, str(srv.Databases[0].Name))
            tmsl = json.dumps(cmd)
        results = srv.Execute(tmsl)
        msgs = []
        errors = False
        for r in results:
            for m in r.Messages:
                msgs.append(str(m.Description))
                if type(m).__name__ == "XmlaError":
                    errors = True
    if not errors and not (isinstance(cmd, dict) and set(cmd) == {"refresh"}):   # a data refresh changes no definition
        try:
            with conn.model() as (_db, model):   # definition changed outside Connection.save: tell Desktop
                mark_unsaved(model, conn.port)
        except Exception:
            pass
    return {"ok": not errors, "messages": msgs}


def refresh_model(conn: Connection, tables: Optional[list[str]] = None, kind: str = "full") -> dict:
    """Refresh through the engine (TMSL), without the Desktop UI."""
    with conn.server() as srv:
        db = str(srv.Databases[0].Name)
    objs = [{"database": db, "table": t} for t in tables] if tables else [{"database": db}]
    return execute_tmsl(conn, json.dumps({"refresh": {"type": kind, "objects": objs}}))


def clear_cache(conn: Connection) -> None:
    """Empty the engine's query cache (XMLA ClearCache), for cold-cache timings."""
    with conn.server() as srv:
        db_id = str(srv.Databases[0].ID)
        srv.Execute('<ClearCache xmlns="http://schemas.microsoft.com/analysisservices/2003/engine">'
                    f"<Object><DatabaseID>{db_id}</DatabaseID></Object></ClearCache>")


def unloaded_tables(conn: Connection) -> list[str]:
    """Power Query tables that never got data (just created). Desktop's Refresh button skips them."""
    with conn.model() as (_db, model):
        return [str(t.Name) for t in model.Tables
                if any(str(p.SourceType) == "M" and str(p.State) == "NoData" for p in t.Partitions)]


def max_refreshed(conn: Connection) -> Optional[str]:
    with conn.model() as (_db, model):
        best = None
        for t in model.Tables:
            for p in t.Partitions:
                try:
                    v = p.RefreshedTime.ToString("o")
                except Exception:
                    continue
                if best is None or v > best:
                    best = v
        return best


def measure_names(conn: Connection, table: Optional[str] = None) -> list[tuple[str, str]]:
    with conn.model() as (_db, model):
        out = []
        for t in model.Tables:
            if table and str(t.Name).lower() != table.lower():
                continue
            for m in t.Measures:
                out.append((str(t.Name), str(m.Name)))
        return out


def column_list(conn: Connection, table: str) -> tuple[str, list[tuple[str, str]]]:
    with conn.model() as (_db, model):
        t = find_table(model, table)
        return str(t.Name), [(str(c.Name), str(c.DataType)) for c in t.Columns if str(c.Type) != "RowNumber"]


def q(name: str) -> str:
    """Quote a table name for DAX."""
    return "'" + name.replace("'", "''") + "'"


def b(name: str) -> str:
    return "[" + name.replace("]", "]]") + "]"


_VOLATILE = {"modifiedTime", "structureModifiedTime", "refreshedTime", "lastUpdate", "lastSchemaUpdate",
             "lastProcessed", "createdTimestamp", "state", "errorMessage", "id"}
_MEASURE_KEYS = {"name", "expression", "formatString", "displayFolder", "description", "isHidden", "lineageTag",
                 "annotations", "dataCategory"}
# set by the engine from the expression (read-only in TOM): ignored when comparing, never written back
_MEASURE_COMPUTED = {"dataType"} | _VOLATILE


def _measure_def(m: dict) -> dict:
    return {k: _strip_volatile(v) for k, v in m.items() if k not in _MEASURE_COMPUTED}


def _strip_volatile(node: Any, drop_measures: bool = False) -> Any:
    if isinstance(node, dict):
        return {k: _strip_volatile(v, drop_measures) for k, v in node.items()
                if k not in _VOLATILE and not (drop_measures and k == "measures")}
    if isinstance(node, list):
        return [_strip_volatile(v, drop_measures) for v in node]
    return node


def restore_measures_live(conn: Connection, bim: Path) -> Optional[dict]:
    """Bring the live model back to a snapshot WITHOUT reopening Desktop, when the snapshot differs from the live
    model in measures only (the usual undo: a measure added, changed, renamed or deleted). Returns what changed,
    or None when anything else differs (then the caller restores the files and reopens)."""
    load_clr()
    snap = json.loads(Path(bim).read_text(encoding="utf-8"))
    with conn.server() as srv:
        live = json.loads(str(T.JsonSerializer.SerializeDatabase(srv.Databases[0])))
    s_model, l_model = snap.get("model", {}), live.get("model", {})
    if _strip_volatile(s_model, True) != _strip_volatile(l_model, True):
        return None
    want: dict[tuple[str, str], dict] = {}
    for t in s_model.get("tables", []):
        for m in t.get("measures", []):
            if set(m) - _MEASURE_KEYS - _MEASURE_COMPUTED:
                return None   # KPIs, dynamic format strings, ...: not rebuilt here
            want[(t["name"], m["name"])] = m
    have = {(t["name"], m["name"]): m for t in l_model.get("tables", []) for m in t.get("measures", [])}
    strip = _measure_def
    if {k: strip(v) for k, v in want.items()} == {k: strip(v) for k, v in have.items()}:
        return {"changed": [], "added": [], "removed": []}

    def text(v: Any) -> str:
        return "\n".join(v) if isinstance(v, list) else str(v or "")

    out = {"changed": [], "added": [], "removed": []}
    with conn.model() as (_db, model):
        for (tn, mn), m in have.items():
            if (tn, mn) not in want:
                t = find_table(model, tn)
                t.Measures.Remove(next(x for x in t.Measures if str(x.Name) == mn))
                out["removed"].append(f"{tn}[{mn}]")
        for (tn, mn), m in want.items():
            if (tn, mn) in have and strip(have[(tn, mn)]) == strip(m):
                continue
            t = find_table(model, tn)
            obj = next((x for x in t.Measures if str(x.Name) == mn), None)
            if obj is None:
                obj = T.Measure()
                obj.Name = mn
                if m.get("lineageTag"):
                    obj.LineageTag = m["lineageTag"]
                t.Measures.Add(obj)
                out["added"].append(f"{tn}[{mn}]")
            else:
                out["changed"].append(f"{tn}[{mn}]")
            obj.Expression = text(m.get("expression"))
            obj.FormatString = m.get("formatString") or ""
            obj.DisplayFolder = m.get("displayFolder") or ""
            obj.Description = text(m.get("description"))
            obj.IsHidden = bool(m.get("isHidden", False))
            obj.DataCategory = m.get("dataCategory") or ""
            obj.Annotations.Clear()
            for a in m.get("annotations", []) or []:
                ann = T.Annotation()
                ann.Name = a["name"]
                ann.Value = text(a.get("value"))
                obj.Annotations.Add(ann)
        conn.save(model)
    return out


def bim_to_tmdl(bim: Path, folder: Path) -> frozenset:
    """Write a model snapshot (.bim) as TMDL files (the .pbip model format) into folder. Returns its object names
    (same shape as structure()) so the restore can be checked after Desktop reopens."""
    load_clr()
    db = T.JsonSerializer.DeserializeDatabase(Path(bim).read_text(encoding="utf-8"))
    T.TmdlSerializer.SerializeDatabaseToFolder(db, str(folder))
    out = set()
    for t in db.Model.Tables:
        tn = str(t.Name)
        out.add(("table", tn))
        for c in t.Columns:
            out.add(("column", tn, str(c.Name)))
        for m in t.Measures:
            out.add(("measure", tn, str(m.Name)))
    return frozenset(out)

