"""The tools AI apps see: a few broad tools with an `action`, built on the single-purpose functions.

Each single-purpose function (registered with @mcp.tool() in server/extra/perf/design) is moved out of the tool list
into ORIGINALS and reached through a route (tool, action). The combined tool's parameters are the union of its
actions' parameters; the dispatcher checks which belong to the chosen action and passes only the ones given, so each
function keeps its own defaults.
"""
from __future__ import annotations

import inspect
import re
import typing
from typing import Any, Literal, Optional

# tool -> (summary, {action: original function name}, default action or None)
GROUPS: dict[str, tuple[str, dict[str, str], Optional[str]]] = {
    "project": ("Find Power BI projects (.pbip) on this PC and choose the one report tools work on.",
                {"find": "find_projects", "set": "set_project"}, None),
    "desktop": ("Control the Power BI Desktop window: open, close, save, reload, refresh data, go to a page, "
                "click a ribbon button, dismiss popups, close extra windows, publish.",
                {"open": "open_report", "close": "close_report", "save": "save_report", "reload": "reload_report",
                 "refresh": "refresh_data", "go_to_page": "go_to_page", "click_button": "click_desktop_button",
                 "dismiss_popups": "dismiss_popups", "cleanup": "cleanup_instances", "publish": "publish_report"},
                None),
    "screenshot": ("See the open report: a page (default), one visual, the whole Desktop window, or an animated GIF.",
                   {"page": "screenshot_page", "visual": "screenshot_visual", "window": "screenshot",
                    "gif": "record_gif"}, "page"),
    "interact": ("Use the open report like a person: click a slicer item, hover a visual (tooltip), click a visual.",
                 {"click_slicer": "click_slicer", "hover": "hover_visual", "click": "click_visual"}, None),
    "dax": ("Check and measure DAX: validate an expression, run DAX tests, time a query, measure dependencies, "
            "slowest measures.",
            {"validate": "validate_dax", "test": "assert_dax", "profile": "profile_query",
             "dependencies": "measure_dependencies", "profile_measures": "profile_measures"}, None),
    "measure": ("Create measures (live): a DAX measure, time-intelligence variants, a colour measure for "
                "conditional formatting, or set the number format of a measure/column.",
                {"create": "create_measure", "time_intelligence": "add_time_intelligence",
                 "color": "create_color_measure", "number_format": "set_number_format"}, None),
    "table": ("Create and inspect tables (live): calculated, import (Power Query), date table, columns, "
              "calculated columns, hierarchies, calculation groups, profile a table's data.",
              {"calculated": "create_calculated_table", "import": "create_import_table", "date": "create_date_table",
               "add_column": "add_column", "calculated_column": "create_calculated_column",
               "hierarchy": "create_hierarchy", "calculation_group": "create_calculation_group",
               "profile": "profile_table"}, None),
    "power_query": ("Read or change Power Query (M) scripts (live). Run desktop(action='refresh') afterwards.",
                    {"get": "get_power_query", "set": "set_power_query", "set_shared": "set_shared_query"}, None),
    "relationship": ("Create, change or delete relationships, or get suggestions from the data (live).",
                     {"create": "create_relationship", "update": "update_relationship",
                      "suggest": "suggest_relationships"}, None),
    "role": ("Row-level security: create a role, or test a query as that role (live).",
             {"create": "create_role", "test": "test_role"}, None),
    "model": ("Other model changes (live): set any property, delete an object, run TMSL, list model snapshots "
              "(saved before every model edit), write model documentation.",
              {"set_property": "set_property", "delete": "delete_model_object", "tmsl": "execute_tmsl",
               "snapshots": "list_model_snapshots", "document": "document_model"}, None),
    "page": ("Report pages (edits the .pbip files; the report must be closed, or use edit_report): list, add, "
             "update, delete, duplicate, reorder, background, auto layout, mobile layout.",
             {"list": "list_pages", "add": "add_page", "update": "update_page", "delete": "delete_page",
              "duplicate": "duplicate_page", "reorder": "reorder_pages", "background": "set_page_background",
              "auto_layout": "auto_layout", "mobile_layout": "generate_mobile_layout"}, None),
    "visual": ("Report visuals (edits the .pbip files; the report must be closed, or use edit_report): list, "
               "visual types, read/write raw JSON, add, add text box, set or remove fields, change type, "
               "move/resize, delete.",
               {"list": "list_visuals", "types": "visual_types", "get_json": "get_visual_json",
                "set_json": "set_visual_json", "add": "add_visual", "add_textbox": "add_textbox",
                "set_fields": "set_visual_fields", "remove_field": "remove_visual_field",
                "change_type": "change_visual_type", "move": "move_visual", "delete": "delete_visual"}, None),
    "format_visual": ("Format a visual (title, colours, labels, legend), colour it by a measure, or style a slicer.",
                      {"format": "format_visual", "color_by_measure": "color_by_measure",
                       "style_slicer": "style_slicer"}, "format"),
    "filter": ("Report, page and visual filters, and the slicer/filter state saved in the files (a common cause "
               "of 'wrong numbers').",
               {"add": "add_filter", "list": "list_filters", "remove": "remove_filter",
                "saved_state": "list_saved_state", "reset_state": "reset_report_state"}, None),
    "theme": ("Apply a report theme (preset or JSON), or build one from an image.",
              {"apply": "apply_theme", "from_image": "theme_from_image"}, None),
    "backup": ("Undo: 'timeline' lists undo points for report AND model edits together, 'undo' brings both back to "
               "one point in one step. Also report-only backups (list, rollback, diff) and git commit.",
               {"timeline": "list_timeline", "undo": "undo_to",
                "list": "list_backups", "rollback": "rollback_report", "diff": "diff_report",
                "git_commit": "git_commit_project"}, None),
    "custom_visual": ("Custom visuals (.pbiviz): list, install, build, build+install+screenshot loop, new project.",
                      {"list": "list_custom_visuals", "install": "install_custom_visual",
                       "build": "build_custom_visual", "dev_loop": "custom_visual_dev_loop",
                       "scaffold": "scaffold_custom_visual"}, None),
    "check_report": ("Check the report: full review (default: layout, design, data issues), 'data' (does every "
                     "visual show the right numbers: errors, empty visuals and why, values on screen vs the model), "
                     "layout only, file/schema validation, image measures.",
                     {"review": "review_report", "data": "check_data", "layout": "check_layout",
                      "validate": "validate_report",
                      "image_measures": "lint_image_measures"}, "review"),
}
# shown as they are
KEEP = ["status", "connect", "doctor", "describe_model", "run_dax_query", "edit_report", "performance_audit"]

ORIGINALS: dict[str, Any] = {}           # old tool name -> raw function
ROUTE: dict[str, tuple[str, str]] = {}   # old tool name -> (tool, action)
COMBINED: dict[str, Any] = {}            # combined tool name -> dispatcher


# ---------------------------------------------------------------- old names in our own messages

for _tool, (_s, _acts, _d) in GROUPS.items():
    for _action, _old in _acts.items():
        ROUTE[_old] = (_tool, _action)
# format_visual keeps its name (its default action is the old tool)
_OLD_RE = re.compile(r"\b(" + "|".join(map(re.escape, sorted((o for o in ROUTE if o not in GROUPS), key=len,
                                                               reverse=True))) + r")\b(\()?")


def modernize(text: str) -> str:
    """'call list_visuals' -> "call visual(action='list')"; 'close_report(force=True)' ->
    "desktop(action='close', force=True)"."""
    if not isinstance(text, str):
        return text

    def sub(m: re.Match) -> str:
        old, paren = m.group(1), m.group(2)
        tool, action = ROUTE[old]
        if paren is None:
            return f"{tool}(action='{action}')"
        rest = m.string[m.end():m.end() + 1]
        return f"{tool}(action='{action}'" + ("" if rest == ")" else ", ")
    return _OLD_RE.sub(sub, text)


HINT_KEYS = {"next", "fix", "undo", "note", "hint", "warnings", "problems", "error"}


def _modernize_hints(obj: Any) -> Any:
    """Only our own hint fields: never data (visual JSON, query rows, model metadata)."""
    if isinstance(obj, dict):
        return {k: (_deep(v) if k in HINT_KEYS else _modernize_hints(v)) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_modernize_hints(v) for v in obj]
    return obj


def _deep(v: Any) -> Any:
    if isinstance(v, str):
        return modernize(v)
    if isinstance(v, list):
        return [_deep(x) for x in v]
    if isinstance(v, dict):
        return {k: _deep(x) for k, x in v.items()}
    return v


# ---------------------------------------------------------------- building

def _hints(fn) -> dict:
    try:
        return typing.get_type_hints(inspect.unwrap(fn))
    except Exception:
        return {}


def _base(t):
    """Optional[X] -> X, so int and Optional[int] count as the same type."""
    args = [a for a in typing.get_args(t) if a is not type(None)]
    return args[0] if typing.get_origin(t) in (typing.Union, getattr(__import__("types"), "UnionType", None)) \
        and len(args) == 1 else t


def _make(tool: str, summary: str, actions: dict[str, str], default: Optional[str]):
    params: dict[str, inspect.Parameter] = {}
    types: dict[str, set] = {}
    spec: dict[str, tuple[list[str], list[str]]] = {}
    lines = []
    for action, old in actions.items():
        fn = ORIGINALS[old]
        sig, hints = inspect.signature(fn), _hints(fn)
        need = [n for n, p in sig.parameters.items() if p.default is inspect.Parameter.empty]
        opt = [n for n, p in sig.parameters.items() if p.default is not inspect.Parameter.empty]
        spec[action] = (need, opt)
        for n in need + opt:
            types.setdefault(n, set()).add(_base(hints.get(n, Any)))
        desc = modernize(re.sub(r"\s+", " ", inspect.getdoc(fn) or "").strip())   # whole text: allowed values matter
        lines.append(f"- {action}: {desc}" + (f" Needs {', '.join(need)}." if need else "")
                     + (f" Optional: {', '.join(opt)}." if opt else ""))
    ann: dict[str, Any] = {}
    act_type = Literal.__getitem__(tuple(actions))
    params["action"] = inspect.Parameter("action", inspect.Parameter.KEYWORD_ONLY, annotation=act_type,
                                         default=default if default else inspect.Parameter.empty)
    ann["action"] = act_type
    for n, ts in types.items():
        t = next(iter(ts)) if len(ts) == 1 else Any
        t = Optional[t] if t is not Any else Any
        params[n] = inspect.Parameter(n, inspect.Parameter.KEYWORD_ONLY, annotation=t, default=None)
        ann[n] = t
    order = sorted(params.values(), key=lambda p: p.default is not inspect.Parameter.empty)

    def dispatch(**kw):
        action = kw.pop("action", None) or default
        if action not in actions:
            raise ValueError(f"BAD_ARGUMENTS: {tool} action must be one of {list(actions)}")
        need, opt = spec[action]
        given = {k: v for k, v in kw.items() if v is not None}
        wrong = [k for k in given if k not in need and k not in opt]
        missing = [k for k in need if k not in given]
        if wrong or missing:
            raise ValueError(
                f"BAD_ARGUMENTS: {tool}(action='{action}')"
                + (f" needs {missing}" if missing else "") + (" and" if wrong and missing else "")
                + (f" does not take {wrong}" if wrong else "")
                + f". It takes: {need + opt}.")
        return ORIGINALS[actions[action]](**given)

    dispatch.__name__ = tool
    dispatch.__signature__ = inspect.Signature(order)
    dispatch.__annotations__ = ann
    dispatch.__doc__ = summary + "\nActions:\n" + "\n".join(lines)
    return dispatch


def _with_hints(fn):
    """Outermost wrapper: old tool names in our messages become the new calls."""
    import functools

    @functools.wraps(fn)
    def wrapped(*a, **k):
        try:
            r = fn(*a, **k)
        except Exception as e:
            raise RuntimeError(modernize(str(e))) from e
        if isinstance(r, list):   # e.g. [json text, Image]
            return [_json_hints(x) if isinstance(x, str) else _modernize_hints(x) for x in r]
        return _modernize_hints(r)
    return wrapped


def _json_hints(s: str) -> str:
    import json
    try:
        return json.dumps(_modernize_hints(json.loads(s)), default=str)
    except Exception:
        return s


def build(mcp, on_error=None, on_start=None, on_end=None) -> int:
    """Replace the single-purpose tools with the combined ones. Returns the number of tools shown."""
    from . import errors
    tm = mcp._tool_manager
    for name, t in list(tm._tools.items()):
        ORIGINALS[name] = t.fn
    routed = [o for _, acts, _ in GROUPS.values() for o in acts.values()]
    missing = set(ORIGINALS) - set(routed) - set(KEEP)
    twice = {o for o in routed if routed.count(o) > 1}
    if missing or twice or set(routed) - set(ORIGINALS):
        raise RuntimeError(f"tool routes broken: unrouted {missing}, twice {twice}, "
                           f"unknown {set(routed) - set(ORIGINALS)}")
    keep = {n: tm._tools[n] for n in KEEP}
    tm._tools.clear()
    for n in KEEP:
        t = keep[n]
        t.description = modernize(t.description)
        tm._tools[n] = t
    for tool, (summary, acts, default) in GROUPS.items():
        COMBINED[tool] = _make(tool, summary, acts, default)
        mcp.add_tool(COMBINED[tool], name=tool, description=COMBINED[tool].__doc__)
    for t in tm._tools.values():
        t.parameters = _slim(t.parameters)
    errors.wrap_tools(mcp, on_error, on_start, on_end)
    for t in tm._tools.values():
        t.fn = _with_hints(t.fn)
    return len(tm._tools)


def _slim(schema: Any) -> Any:
    """Smaller schemas for every chat: no auto titles, and 'X or null' (optional) written as X. The arguments are
    still validated against the full model."""
    if isinstance(schema, dict):
        out = {}
        for k, v in schema.items():
            if k == "title" and isinstance(v, str):
                continue
            out[k] = _slim(v) if k not in ("properties", "$defs") else {n: _slim(x) for n, x in v.items()}
        any_of = out.get("anyOf")
        if isinstance(any_of, list):
            rest = [x for x in any_of if x != {"type": "null"}]
            if len(rest) == 1 and len(rest) < len(any_of):
                out.pop("anyOf")
                out = {**rest[0], **out}
        if out.get("default", 0) is None:
            out.pop("default")
        return out
    if isinstance(schema, list):
        return [_slim(x) for x in schema]
    return schema


def resolve(step_tool: str, args: dict) -> tuple[str, Any, dict]:
    """edit_report step -> (old name, function, args). Accepts new {'tool': 'visual', 'action': 'add'} and old names."""
    args = dict(args or {})
    if step_tool in GROUPS:
        acts, default = GROUPS[step_tool][1], GROUPS[step_tool][2]
        action = args.pop("action", None) or default
        if action not in acts:
            raise ValueError(f"BAD_ARGUMENTS: {step_tool} action must be one of {list(acts)}")
        return acts[action], (lambda **k: COMBINED[step_tool](action=action, **k)), args
    if step_tool in ORIGINALS:
        return step_tool, ORIGINALS[step_tool], args
    raise ValueError(f"BAD_ARGUMENTS: unknown tool {step_tool!r}")
