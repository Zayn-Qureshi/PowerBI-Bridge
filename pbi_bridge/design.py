"""Design quality: readability (contrast), consistency (fonts, colours, grid), layout templates, and batch editing."""
from __future__ import annotations

import json
import re
from typing import Any, Optional


from . import desktop
from . import report as rpt
from .report import read_json, write_json
from .server import S, _project, mcp

HEX = re.compile(r"^#?[0-9A-Fa-f]{6}$")
NEUTRAL_SAT = 0.12


# ================================================================ colour helpers

def _rgb(h: str) -> tuple[float, float, float]:
    h = h.lstrip("#")
    return tuple(int(h[i:i + 2], 16) / 255 for i in (0, 2, 4))  # type: ignore[return-value]


def _lum(h: str) -> float:
    def ch(c):
        return c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4
    r, g, b = (ch(c) for c in _rgb(h))
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def contrast(a: str, b: str) -> float:
    la, lb = sorted((_lum(a), _lum(b)), reverse=True)
    return (la + 0.05) / (lb + 0.05)


def _sat(h: str) -> float:
    import colorsys
    return colorsys.rgb_to_hls(*_rgb(h))[2]


def _lit_color(node: Any) -> Optional[str]:
    """'#RRGGBB' from a {solid: {color: {expr: {Literal: {Value: "'#..'"}}}}} property, else None."""
    try:
        v = node["solid"]["color"]["expr"]["Literal"]["Value"].strip("'")
        return "#" + v.lstrip("#").upper() if HEX.match(v) else None
    except (KeyError, TypeError, AttributeError):
        return None


def _lit(node: Any) -> Any:
    try:
        return node["expr"]["Literal"]["Value"]
    except (KeyError, TypeError):
        return None


def _first_props(container: dict, key: str) -> dict:
    for e in container.get(key, []):
        if "selector" not in e:
            return e.get("properties", {})
    return {}


def _theme(p: rpt.ReportProject) -> dict:
    try:
        rj = read_json(p.definition / "report.json")
        name = rj.get("themeCollection", {}).get("customTheme", {}).get("name")
        if name:
            f = p.report_dir / "StaticResources" / "RegisteredResources" / name
            if f.is_file():
                return read_json(f)
    except Exception:
        pass
    return {}


def _theme_defaults(theme: dict) -> tuple[str, str]:
    """(visual background, title text colour) the theme gives visuals by default."""
    bg, fg = "#FFFFFF", theme.get("foreground", "#252423")
    try:
        bg = theme["visualStyles"]["*"]["*"]["background"][0]["color"]["solid"]["color"]
    except (KeyError, IndexError, TypeError):
        bg = theme.get("background", bg)
    try:
        fg = theme["visualStyles"]["*"]["*"]["title"][0]["fontColor"]["solid"]["color"]
    except (KeyError, IndexError, TypeError):
        fg = theme.get("textClasses", {}).get("title", {}).get("color", fg)
    return (bg if HEX.match(str(bg)) else "#FFFFFF"), (fg if HEX.match(str(fg)) else "#252423")


def _page_bg(p: rpt.ReportProject, pid: str, theme: dict) -> str:
    pj = read_json(p.pages_dir / pid / "page.json")
    c = _lit_color(_first_props(pj.get("objects", {}), "background").get("color"))
    if c:
        return c
    try:
        return theme["visualStyles"]["page"]["*"]["background"][0]["color"]["solid"]["color"]
    except (KeyError, IndexError, TypeError):
        return "#FFFFFF"


# ================================================================ design review

def design_findings(p: rpt.ReportProject, pid: str) -> list[dict]:
    disp = p._page_display(pid)
    theme = _theme(p)
    t_bg, t_fg = _theme_defaults(theme)
    page_bg = _page_bg(p, pid, theme)
    f: list[dict] = []
    title_sizes, fonts, colors, off_grid = {}, set(), set(), []

    def add(sev, issue, fix, visual=None):
        f.append({"page": disp, "severity": sev, "category": "design", "issue": issue, "fix": fix,
                  **({"visual": visual} if visual else {})})

    for vf in sorted((p.pages_dir / pid / "visuals").glob("*/visual.json")):
        d = read_json(vf)
        v = d.get("visual", {})
        vt = v.get("visualType", "")
        title = rpt._visual_title(d) or vt or d.get("name")
        vco, obj = v.get("visualContainerObjects", {}), v.get("objects", {})
        bgp = _first_props(vco, "background")
        bg_show = _lit(bgp.get("show"))
        bg = _lit_color(bgp.get("color")) or (page_bg if bg_show == "false" else t_bg)
        tp = _first_props(vco, "title")
        if _lit(tp.get("show")) != "false" and vt not in ("textbox", "shape", "image", "basicShape"):
            fg = _lit_color(tp.get("fontColor")) or t_fg
            size = _lit(tp.get("fontSize"))
            size_f = float(str(size).rstrip("DL")) if size else 12.0
            title_sizes.setdefault(round(size_f), []).append(title)
            fam = _lit(tp.get("fontFamily"))
            if fam:
                fonts.add(str(fam).strip("'"))
            need = 3.0 if size_f >= 14 else 4.5
            ratio = contrast(fg, bg)
            if ratio < need:
                add("warn", f"title text {fg} on {bg} has contrast {ratio:.1f}:1 (needs {need}:1)",
                    "Darken the text or lighten the background (format_visual font_color / background).", title)
        # text inside textboxes
        if vt == "textbox":
            for para in _first_props(obj, "general").get("paragraphs", []) or []:
                for run in para.get("textRuns", []):
                    st = run.get("textStyle", {})
                    c = st.get("color")
                    if c and HEX.match(c):
                        r = contrast(c, bg if bg_show != "false" else page_bg)
                        sz = float(str(st.get("fontSize", "12")).rstrip("pt") or 12)
                        if r < (3.0 if sz >= 14 else 4.5):
                            add("warn", f"text {c} has contrast {r:.1f}:1 on its background", "Use darker/lighter text.", title)
                    if st.get("fontFamily"):
                        fonts.add(st["fontFamily"].split(",")[0].strip("' "))
        # colours used for data
        for key in ("dataPoint", "labels", "items", "values"):
            for e in obj.get(key, []):
                for prop in e.get("properties", {}).values():
                    c = _lit_color(prop) if isinstance(prop, dict) else None
                    if c and _sat(c) > NEUTRAL_SAT:
                        colors.add(c)
        pos = d.get("position", {})
        if any(abs(pos.get(k, 0) - round(pos.get(k, 0) / 4) * 4) > 0.5 for k in ("x", "y", "width", "height")):
            off_grid.append(title)
    if len(title_sizes) > 3:
        add("info", f"{len(title_sizes)} different title sizes: {sorted(title_sizes)}",
            "Use 2-3 sizes: one for the page heading, one for visual titles.")
    if len(fonts) > 2:
        add("info", f"{len(fonts)} font families: {sorted(fonts)}", "Stick to one family (e.g. Segoe UI) with 2 weights.")
    if len(colors) > 8:
        add("info", f"{len(colors)} different accent colours", "Use the theme's 5-8 colours; colour should mean something.")
    if len(off_grid) > 2:
        add("info", f"{len(off_grid)} visuals not on a 4 px grid", "auto_layout(page, template=...) snaps them to an 8 px grid.",
            ", ".join(off_grid[:6]))
    return f


# ================================================================ layout templates

def _kind(d: dict) -> str:
    v = d.get("visual", {})
    vt = (v.get("visualType") or "").lower()
    if "visualGroup" in d:
        return "group"
    if vt in ("textbox",):
        return "heading"
    if vt in ("shape", "basicshape", "image", "actionbutton"):
        return "decor"
    if "slicer" in vt:
        return "slicer"
    if vt in ("card", "cardvisual", "multirowcard", "kpi", "gauge") or "kpi" in vt or "card" in vt:
        return "card"
    if vt in ("tableex", "pivottable"):
        return "table"
    return "chart"


def layout_page(p: rpt.ReportProject, page: str, template: str, margin: int = 16, gap: int = 16) -> list[dict]:
    """template: 'dashboard' (heading + slicers on one bar, KPI row, charts in a 2-column grid, tables at the bottom)
    or 'focus' (KPIs and slicers in a left column, one large main chart, the rest beside it)."""
    pid = p.resolve_page(page)
    pw, ph = p._page_size(pid)
    items = []
    for vf in (p.pages_dir / pid / "visuals").glob("*/visual.json"):
        d = read_json(vf)
        if d.get("parentGroupName"):
            continue
        items.append([vf, d, _kind(d)])
    items.sort(key=lambda it: (it[1].get("position", {}).get("y", 0), it[1].get("position", {}).get("x", 0)))

    def snap(v):
        return round(v / 8) * 8

    placed = []

    def put(it, x, y, w, h):
        pos = it[1].setdefault("position", {})
        # snap the edges, not the sizes, so neighbours keep identical gaps
        x0, y0 = snap(x), snap(y)
        pos.update({"x": float(x0), "y": float(y0), "width": float(snap(x + w) - x0), "height": float(snap(y + h) - y0)})
        write_json(it[0], it[1])
        placed.append({"visual": rpt._visual_title(it[1]) or it[1].get("visual", {}).get("visualType"),
                       **{k: int(pos[k]) for k in ("x", "y", "width", "height")}})

    by = {k: [it for it in items if it[2] == k] for k in ("heading", "slicer", "card", "chart", "table")}
    inner_w = pw - 2 * margin
    y = margin
    if template == "dashboard":
        bar_h = 56
        heads, slic = by["heading"], by["slicer"]
        if heads or slic:
            head_w = inner_w * (0.45 if slic else 1.0)
            for it in heads[:1]:
                put(it, margin, y, head_w, bar_h)
            if slic:
                sw = (inner_w - head_w - gap * len(slic)) / len(slic) if heads else (inner_w - gap * (len(slic) - 1)) / len(slic)
                x0 = margin + (head_w + gap if heads else 0)
                for i, it in enumerate(slic):
                    put(it, x0 + i * (sw + gap), y, sw, bar_h)
            y += bar_h + gap
            for it in heads[1:]:
                put(it, margin, y, inner_w, 40)
                y += 40 + gap
        cards = by["card"]
        if cards:
            cw = (inner_w - gap * (len(cards) - 1)) / len(cards)
            for i, it in enumerate(cards):
                put(it, margin + i * (cw + gap), y, cw, 104)
            y += 104 + gap
        charts, tables = by["chart"], by["table"]
        rows = [charts[i:i + 2] for i in range(0, len(charts), 2)]
        n_rows = len(rows) + (1 if tables else 0)
        if n_rows:
            row_h = max(160, (ph - margin - y - gap * (n_rows - 1)) / n_rows)
            for row in rows:
                w = (inner_w - gap * (len(row) - 1)) / len(row)
                for i, it in enumerate(row):
                    put(it, margin + i * (w + gap), y, w, row_h)
                y += row_h + gap
            if tables:
                w = (inner_w - gap * (len(tables) - 1)) / len(tables)
                for i, it in enumerate(tables):
                    put(it, margin + i * (w + gap), y, w, row_h)
    elif template == "focus":
        side_w = snap(inner_w * 0.24)
        main_x = margin + side_w + gap
        main_w = inner_w - side_w - gap
        sy = margin
        for it in by["heading"][:1]:
            put(it, margin, sy, inner_w, 48)
            sy += 48 + gap
        top = sy
        left = by["slicer"] + by["card"]
        if left:
            h = (ph - margin - top - gap * (len(left) - 1)) / len(left)
            for i, it in enumerate(left):
                put(it, margin, top + i * (h + gap), side_w, min(h, 140 if it[2] == "card" else 64))
        rest = by["chart"] + by["table"]
        if rest:
            main, others = rest[0], rest[1:]
            main_h = (ph - margin - top) * (0.62 if others else 1.0) - (gap if others else 0)
            put(main, main_x, top, main_w, main_h)
            if others:
                oy = top + main_h + gap
                w = (main_w - gap * (len(others) - 1)) / len(others)
                for i, it in enumerate(others):
                    put(it, main_x + i * (w + gap), oy, w, ph - margin - oy)
    else:
        raise ValueError("template: dashboard | focus")
    return placed


# ================================================================ batch editing

REPORT_EDIT_TOOLS = {
    "add_page", "update_page", "delete_page", "duplicate_page", "reorder_pages", "add_visual", "add_textbox",
    "set_visual_fields", "remove_visual_field", "change_visual_type", "move_visual", "format_visual", "set_visual_json",
    "delete_visual", "auto_layout", "add_filter", "remove_filter", "install_custom_visual", "reset_report_state",
    "color_by_measure", "style_slicer", "apply_theme", "theme_from_image", "set_page_background",
    "generate_mobile_layout", "rollback_report",
}


@mcp.tool()
def edit_report(steps: list[dict], reopen: bool = True, screenshot_page: Optional[str] = None,
                stop_on_error: bool = True):
    """Make several report edits in one round, then validate and (optionally) screenshot a page.
    If the report is open in Desktop, it stays open: Desktop's unsaved work is saved, the edits are written and
    Desktop reloads the files once (about a second; unsaved model changes are kept), then saves. Desktops that
    cannot reload (older version, bridge turned off) are closed, edited and reopened instead.
    steps: [{'tool': 'visual', 'action': 'add', 'args': {'page': ..., 'visual_type': ..., 'fields': [...]}},
            {'tool': 'format_visual', 'args': {...}}, {'tool': 'page', 'action': 'auto_layout', 'args': {...}}, ...]
    Allowed: the report-editing actions of page, visual, format_visual, filter (add, remove, reset_state), theme,
    custom_visual (install) and backup (rollback)."""
    from . import tools
    from .errors import explain
    from .server import _live_finish, _live_prepare, _open_instance, _take_lock, open_report
    p = _project()
    plan, bad = [], []
    for st in steps:
        try:
            args = dict(st.get("args") or {})
            if st.get("action"):
                args["action"] = st["action"]
            old, fn, args = tools.resolve(st.get("tool", ""), args)
        except ValueError as e:
            bad.append(f"{st.get('tool')}: {e}")
            continue
        if old not in REPORT_EDIT_TOOLS:
            tool, action = tools.ROUTE.get(old, (old, ""))
            bad.append(f"{tool}(action='{action}')" if action else tool)
        plan.append((st.get("tool"), fn, args))
    if bad:
        allowed = sorted(f"{t}(action='{a}')" for o, (t, a) in tools.ROUTE.items() if o in REPORT_EDIT_TOOLS)
        raise ValueError(f"Not report edits: {bad}. Allowed: {allowed}")
    _take_lock(p)
    inst = _open_instance(p)
    live = _live_prepare(p, inst) if inst else None
    first_backup = p.backup("edit-report")
    results = []
    S.batch = True
    try:
        for i, (name, fn, args) in enumerate(plan, 1):
            try:
                r = fn(**args)
                results.append({"step": i, "tool": name, "ok": True,
                                "result": r if isinstance(r, (dict, list, str, int, float, bool, type(None))) else str(r)})
            except Exception as e:
                results.append({"step": i, "tool": name, "ok": False, "error": explain(e)})
                if stop_on_error:
                    break
    finally:
        S.batch = False
    check = p.validate(fetch_schemas=False)
    out = {"steps": results, "ok": all(r["ok"] for r in results) and check["ok"], "undo": f"backup(action='rollback', backup_id='{first_backup}')"}
    if not check["ok"]:
        out["problems"] = check["problems"]
    if live:
        out.update(_live_finish(p, live, check["ok"], reopen=reopen))
        out["mode"] = "reloaded in the open Desktop" if out.get("reloaded") else "closed, edited and reopened"
    elif reopen and screenshot_page:
        out["opened"] = open_report(str(p.pbip))
    if screenshot_page and (live or reopen) and desktop.is_open(p.name):
        from .extra import screenshot_page as shot
        return [json.dumps(out, default=str), shot(screenshot_page)]
    return out
