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
            pos0 = d.get("position", {})
            fit = rpt.ReportProject.textbox_fit_warning(_first_props(obj, "general").get("paragraphs") or [],
                                                        float(pos0.get("width", 0) or 0), float(pos0.get("height", 0) or 0))
            if fit:
                add("warn", "text box text is cut off", fit, title)
        own_bg = bg if bg_show != "false" else page_bg
        # the big number of cards and KPIs (the theme's 'callout' text colour unless the visual sets its own)
        if _kind(d) == "card" and vt in rpt.BUILTIN_TYPES:
            val = (_lit_color(_first_props(obj, "labels").get("color"))
                   or _lit_color(_first_props(obj, "value").get("fontColor"))
                   or theme.get("textClasses", {}).get("callout", {}).get("color")
                   or theme.get("foreground") or "#252423")
            if HEX.match(str(val)):
                r = contrast(val, own_bg)
                if r < 3.0:
                    add("warn", f"the value {val} on {own_bg} has contrast {r:.1f}:1 (needs 3:1)",
                        "Set the value colour (format_visual font_color, or the theme's callout/foreground colour).", title)
        if vt and vt not in rpt.BUILTIN_TYPES and vt != "group" and _lum(own_bg) < 0.18:
            add("info", f"custom visual on a dark background ({own_bg})",
                "Custom visuals often draw dark text of their own: check it is readable in a screenshot, and set its "
                "colours in its own format pane if not.", title)
        if vt in ("tableEx", "pivotTable"):
            h = float(d.get("position", {}).get("height", 0) or 0)
            if 0 < h < 200:
                add("info", f"the table is {int(h)} px high: it shows about {max(1, int((h - 40) / 24))} rows",
                    "Make it taller (240 px or more shows about 8 rows) or give it its own page.", title)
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


def _slicer_mode(d: dict) -> Optional[str]:
    for e in d.get("visual", {}).get("objects", {}).get("data", []):
        m = _lit(e.get("properties", {}).get("mode"))
        if m:
            return str(m).strip("'")
    return None


def _tall_cards(cards: list) -> tuple[float, list]:
    """(typical card height, cards much taller than that): those hold a chart (a donut, a sparkline) and are laid
    out like charts rather than squeezed into a row of plain number cards."""
    heights = sorted(_height_of(it[1]) for it in cards if _height_of(it[1]) > 0)
    typical = heights[len(heights) // 2] if heights else 120.0
    return typical, [it for it in cards if _height_of(it[1]) > 1.6 * max(typical, 104.0)]


def _horizontal(d: dict) -> bool:
    """A slicer whose items are laid out in a row (buttons): it fits the top bar."""
    for e in d.get("visual", {}).get("objects", {}).get("general", []):
        o = _lit(e.get("properties", {}).get("orientation"))
        if o is not None and str(o).rstrip("D").strip("'") in ("1", "1.0", "Horizontal"):
            return True
    return False


def _height_of(d: dict) -> float:
    return float(d.get("position", {}).get("height", 0) or 0)


def layout_page(p: rpt.ReportProject, page: str, template: str, margin: int = 16, gap: int = 16) -> dict:
    """template: 'dashboard' (heading + dropdown slicers on one bar, KPI row, charts in a 2-column grid, tables at
    the bottom) or 'focus' (KPIs and slicers in a left column, one large main chart, the rest beside it).
    Returns {'placed': [...], 'warnings': [...]}: warnings say when something had to be made too small."""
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
    warnings: list[str] = []

    def name_of(it):
        return rpt._visual_title(it[1]) or it[1].get("visual", {}).get("visualType")

    def put(it, x, y, w, h):
        pos = it[1].setdefault("position", {})
        # snap the edges, not the sizes, so neighbours keep identical gaps
        x0, y0 = snap(x), snap(y)
        pos.update({"x": float(x0), "y": float(y0), "width": float(snap(x + w) - x0), "height": float(snap(y + h) - y0)})
        write_json(it[0], it[1])
        placed.append({"visual": name_of(it), **{k: int(pos[k]) for k in ("x", "y", "width", "height")}})

    by = {k: [it for it in items if it[2] == k] for k in ("heading", "slicer", "card", "chart", "table")}
    inner_w = pw - 2 * margin
    y = margin
    if template == "dashboard":
        bar_h = 56
        # the top bar fits dropdown and tile slicers, and list slicers laid out horizontally; a vertical list slicer
        # there would show one item, so it goes to the KPI row instead
        bar_slicers = [it for it in by["slicer"] if (_slicer_mode(it[1]) or "Basic") in ("Dropdown", "Tile")
                       or _horizontal(it[1]) or it[1].get("visual", {}).get("visualType") != "slicer"]
        list_slicers = [it for it in by["slicer"] if it not in bar_slicers]
        heads, slic = by["heading"], bar_slicers
        if heads or slic:
            # title on the left (a text box, or often part of the page background), slicers on the right
            title_w = inner_w * 0.42
            for it in heads[:1]:
                put(it, margin, y, title_w, bar_h)
            if slic:
                weight = [2.0 if _horizontal(it[1]) else 1.0 for it in slic]
                room = inner_w - title_w - gap
                unit = min(240.0, (room - gap * (len(slic) - 1)) / sum(weight))
                x0 = margin + inner_w - (unit * sum(weight) + gap * (len(slic) - 1))
                for it, wt in zip(slic, weight):
                    put(it, x0, y, unit * wt, bar_h)
                    x0 += unit * wt + gap
            y += bar_h + gap
            for it in heads[1:]:
                put(it, margin, y, inner_w, 40)
                y += 40 + gap
        # the KPI row is as tall as a typical card; a card much taller than the others (a donut or a card with a
        # chart inside) is laid out with the charts instead of stretching the whole row
        cards = by["card"]
        typical, tall = _tall_cards(cards)
        row_items = [it for it in cards if it not in tall] + list_slicers
        if row_items:
            card_h = max(104.0, min(160.0, typical))
            if list_slicers:
                card_h = max(card_h, 160.0)
            cw = (inner_w - gap * (len(row_items) - 1)) / len(row_items)
            for i, it in enumerate(row_items):
                put(it, margin + i * (cw + gap), y, cw, card_h)
            y += card_h + gap
        # charts (in reading order) then tables, in a grid with as few columns as fit the page
        cells = sorted(tall + by["chart"], key=lambda it: (it[1].get("position", {}).get("y", 0),
                                                          it[1].get("position", {}).get("x", 0))) + by["table"]
        avail = ph - margin - y
        if cells:
            def need(row):   # a row with a table needs room for a few rows of it
                return 200.0 if any(it[2] == "table" for it in row) else 160.0
            best = None
            for cols in (1, 2, 3, 4):
                rows = [cells[i:i + cols] for i in range(0, len(cells), cols)]
                row_h = (avail - gap * (len(rows) - 1)) / len(rows)
                if cols == 1 and len(cells) > 1 and not by["table"]:
                    continue   # one chart per row only when that is all there is
                if all(row_h >= need(r) for r in rows):
                    best = (rows, row_h)
                    break
            if best is None:
                cols = 4 if len(cells) > 6 else 3
                rows = [cells[i:i + cols] for i in range(0, len(cells), cols)]
                best = (rows, (avail - gap * (len(rows) - 1)) / len(rows))
                warnings.append(f"{len(cells)} charts and tables don't fit one page at a readable size: they were "
                                f"made {int(best[1])} px tall to stay on the page. Move some to another page or "
                                "use template='focus'.")
            rows, row_h = best
            for row in rows:
                weight = [2.0 if it[2] == "table" and len(row) > 1 else 1.0 for it in row]
                unit = (inner_w - gap * (len(row) - 1)) / sum(weight)
                x0 = margin
                for it, wt in zip(row, weight):
                    put(it, x0, y, unit * wt, row_h)
                    x0 += unit * wt + gap
                y += row_h + gap
            small = [name_of(it) for r in rows for it in r if it[2] == "table" and row_h < 200]
            if small:
                warnings.append(f"The table(s) {small} got only {int(row_h)} px (about "
                                f"{max(1, int((row_h - 40) / 24))} rows).")
        if list_slicers:
            warnings.append(f"List slicers {[name_of(t) for t in list_slicers]} were put in the KPI row (the top bar "
                            "only fits dropdown, tile or horizontal slicers). Make them dropdowns to put them in the bar.")
    elif template == "focus":
        side_w = snap(inner_w * 0.24)
        main_x = margin + side_w + gap
        main_w = inner_w - side_w - gap
        sy = margin
        for it in by["heading"][:1]:
            put(it, margin, sy, inner_w, 48)
            sy += 48 + gap
        top = sy
        _typ, tall = _tall_cards(by["card"])
        left = by["slicer"] + [it for it in by["card"] if it not in tall]
        if left:
            # stacked top to bottom: a dropdown needs 64 px, a card up to 140, a list slicer up to 220; when they
            # don't all fit, everything but the dropdowns shrinks by the same factor
            room = ph - margin - top - gap * (len(left) - 1)
            want = [64.0 if it[2] == "slicer" and _slicer_mode(it[1]) == "Dropdown" else
                    140.0 if it[2] == "card" else 220.0 for it in left]
            fixed = sum(w for w, it in zip(want, left) if w == 64.0 and it[2] == "slicer")
            flex = sum(want) - fixed
            k = min(1.0, max(0.0, room - fixed) / flex) if flex else 1.0
            if k < 1.0:
                want = [w if (w == 64.0 and it[2] == "slicer") else w * k for w, it in zip(want, left)]
            if k < 0.6:
                warnings.append(f"{len(left)} cards and slicers don't fit the side column at a readable size. "
                                "Use template='dashboard' or fewer of them.")
            sy2 = top
            for it, h in zip(left, want):
                put(it, margin, sy2, side_w, h)
                sy2 += h + gap
        rest = by["chart"] + tall + by["table"]   # a tall card (donut, chart inside) needs a chart-sized cell
        if rest:
            main, others = rest[0], rest[1:]
            main_h = (ph - margin - top) * (0.62 if others else 1.0) - (gap if others else 0)
            put(main, main_x, top, main_w, main_h)
            if others:
                oy = top + main_h + gap
                weight = [2.0 if it[2] == "table" else 1.0 for it in others]
                unit = (main_w - gap * (len(others) - 1)) / sum(weight)
                ox = main_x
                for it, wt in zip(others, weight):
                    put(it, ox, oy, unit * wt, ph - margin - oy)
                    ox += unit * wt + gap
    else:
        raise ValueError("INVALID_ARGUMENT: template: dashboard | focus")
    off = [x["visual"] for x in placed if x["y"] + x["height"] > ph + 1]
    if off and not any("below the page" in w for w in warnings):
        warnings.append(f"{off} reach below the page: use fewer visuals per page or another template.")
    return {"placed": placed, "warnings": warnings}


# ================================================================ batch editing

REPORT_EDIT_TOOLS = {
    "add_page", "update_page", "delete_page", "duplicate_page", "reorder_pages", "add_visual", "add_textbox",
    "set_visual_fields", "remove_visual_field", "change_visual_type", "move_visual", "format_visual", "set_visual_json",
    "delete_visual", "auto_layout", "add_filter", "remove_filter", "install_custom_visual", "reset_report_state",
    "color_by_measure", "style_slicer", "apply_theme", "theme_from_image", "set_page_background",
    "generate_mobile_layout", "rollback_report", "make_tooltip_page", "make_drillthrough_page", "make_normal_page",
}


@mcp.tool()
def edit_report(steps: list[dict], reopen: bool = True, screenshot_page: Optional[str] = None,
                stop_on_error: bool = True, all_or_nothing: bool = False):
    """Several report edits in one round, then validate and optionally screenshot a page. An open report stays
    open: Desktop's work is saved, the edits are written and Desktop reloads the files once (unsaved model changes
    are kept). Desktops that cannot reload are closed, edited and reopened.
    steps: [{'tool': 'visual', 'action': 'add', 'args': {'page': ..., 'visual_type': ..., 'fields': {...}}},
            {'tool': 'page', 'action': 'auto_layout', 'args': {...}}, ...]
    Allowed: report-editing actions of page, visual, format_visual, filter (add, remove, reset_state), theme,
    custom_visual (install), backup (rollback). A failed step changes nothing; stop_on_error skips the rest;
    all_or_nothing=True undoes every step if any fails."""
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
    first_backup = None
    results = []
    had = set(p.list_backups())
    try:
        about = rpt.ABOUT.set([(str(st.get("tool")), str(st.get("action") or ""), dict(st.get("args") or {})) for st in steps])
        try:
            first_backup = p.backup("edit-report")
        finally:
            rpt.ABOUT.reset(about)
        S.batch = True
        try:
            for i, (name, fn, args) in enumerate(plan, 1):
                p.step_copies = []
                try:
                    r = fn(**args)
                    if isinstance(r, dict):
                        r.pop("backup", None)   # a step has no undo point of its own, only the whole batch has
                    results.append({"step": i, "tool": name, "ok": True,
                                    "result": r if isinstance(r, (dict, list, str, int, float, bool, type(None))) else str(r)})
                except Exception as e:
                    # a step that fails half-way is undone on its own: the steps before it stay
                    if p.step_copies:
                        p.restore_report_definition(p.step_copies[0])
                    results.append({"step": i, "tool": name, "ok": False, "error": explain(e),
                                    "note": "this step changed nothing"})
                    if stop_on_error or all_or_nothing:
                        break
        finally:
            S.batch = False
            p.end_steps()
        failed = not all(r["ok"] for r in results)
        if all_or_nothing and failed:
            p.restore_report_definition(first_backup)
            for bid in set(p.list_backups()) - had:   # the batch's own undo points: nothing of it remains
                p.drop_backup(bid)
            out = {"steps": results, "ok": False, "undone": True,
                   "note": "A step failed, so every step was undone (all_or_nothing): the report is as it was."}
            if live and live["mode"] == "reopen":
                out.update(_live_finish(p, live, True, reopen=reopen))
            return out   # reload mode: Desktop still shows exactly these files
    except Exception:
        # something outside the steps failed: put the files back and bring Desktop back if it was closed for this
        S.batch = False
        if first_backup:
            p.restore_report_definition(first_backup)
            for bid in set(p.list_backups()) - had:
                p.drop_backup(bid)
        if live and live["mode"] == "reopen":
            _live_finish(p, live, True, reopen=reopen)
        raise
    check = p.validate(fetch_schemas=False)
    out = {"steps": results, "ok": all(r["ok"] for r in results) and check["ok"], "undo": f"backup(action='undo', point='{first_backup}')"}
    if failed:
        out["note"] = ("Steps before the failed one were applied (the failed step changed nothing). To make the "
                       "whole batch all-or-nothing, pass all_or_nothing=True.")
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
