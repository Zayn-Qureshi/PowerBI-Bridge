"""Turn raw errors into '[CODE] message' plus one concrete next step, for every tool."""
from __future__ import annotations

import functools
import inspect
import re

# (code, pattern in the error text, next step)
RULES: list[tuple[str, str, str]] = [
    ("SAFE_MODE", r"SAFE_MODE",
     "Tell the user. Only they can turn it off: PowerBI-Bridge window (Start menu) > Overview > Safe mode. Do not make "
     "the change another way."),
    ("QUERY_TIMEOUT", r"(?i)(xml for analysis request timed out|operation (has been|was) cancel+ed.*time|"
                      r"timeout expired|query timed out)",
     "The query ran longer than the engine allows (tom.QUERY_TIMEOUT seconds). Make it smaller: fewer columns, a "
     "filter, TOPN, or profile the slow measure with dax(action='profile')."),
    ("DESKTOP_UNRESPONSIVE", r"DESKTOP_UNRESPONSIVE|-2146233083",   # Windows: UI Automation timed out
     "Look at Power BI Desktop: a dialog may be waiting (doctor(windows=True) lists them), or it is still busy. "
     "Then retry; status() says when the given-up call has ended."),
    ("DESKTOP_BUSY", r"DESKTOP_BUSY",
     "Wait a little and call status(): it shows whether the earlier call has ended. If Desktop is stuck on a "
     "dialog, answer it in Desktop. If Desktop is hung, ask the user before desktop(action='close', save=False, "
     "force=True): it ends Desktop and loses its unsaved changes."),
    ("NOT_CONNECTED", r"NOT_CONNECTED|no longer open on port", "Call status() (or connect(report=...)) to connect again."),
    ("NEEDS_REFRESH", r"does not hold any data because it needs to be recalculated or refreshed",
     "Load the data: desktop(action='refresh'), then run the query again."),
    ("CONNECTION_LOST_DURING_SAVE", r"CONNECTION_LOST_DURING_SAVE", "Check describe_model to see whether the change landed before repeating it."),
    ("NO_DESKTOP", r"Power BI Desktop is not running|No Power BI Desktop report is open", "Open the report: open_report(pbip_path). If that is not possible, the "
     "project's files are still enough for describe_model (tables, columns, measures) and check_report(action='review'), "
     "but say that the numbers are unchecked."),
    ("MULTIPLE_REPORTS", r"Several reports are open", "Say which one: connect(report='Name'). When reports share a name, give the port "
     "instead (status() lists port and file of each)."),
    ("STILL_OPENING", r"STILL_OPENING", "Wait until the report shows in Power BI Desktop (up to a minute), then retry."),
    ("WHICH_REPORT", r"WHICH_REPORT", "Power BI Desktop is busy or shows a dialog: answer it, or wait a little, then retry. If it stays, close the other report "
     "with the same name."),
    ("WRONG_REPORT", r"WRONG_REPORT", "Connect to the project's report with that port: connect(report='port'), or set the other project."),
    ("SAVE_FAILED", r"SAVE_FAILED", "A Desktop dialog may be waiting: doctor(windows=True) shows it. Nothing was closed or changed."),
    ("UNSAVED_CHANGES", r"UNSAVED_CHANGES", "Close with save=True (keeps the work), or force=True only if the changes should be thrown away."),
    ("PBIX_FILE", r"This is a \.pbix file", "Save it as a Power BI Project (.pbip) as the message says, then use that file."),
    ("REPORT_OPEN", r"is open in Power BI Desktop", "Use edit_report(steps=[...]) (closes, edits, reopens), or close_report() first."),
    ("NO_PROJECT", r"No project set|No \.pbip file|Not a \.pbip file", "Call find_projects() then set_project(path)."),
    ("PBIR_LEGACY", r"PBIR-Legacy|old PBIR", "In Desktop: Options > Preview features > enable PBIR, then save the project again."),
    ("NAME_CONFLICT", r"NAME_CONFLICT|already exists|with the same name", "Pick another name, or change the existing object instead."),
    ("AMBIGUOUS_PATH", r"ambiguous paths?", "Create the relationship inactive (active=False) and use USERELATIONSHIP in the measures that need it, or remove the other path."),
    ("BAD_QUERY", r"BAD_QUERY|mining model", "DAX queries start with EVALUATE (e.g. EVALUATE 'Sales'); DMV queries are SELECT ... FROM $SYSTEM.<view>."),
    ("INVALID_ARGUMENT", r"INVALID_ARGUMENT|must be one of|must be #RRGGBB|Colour must be|Give either|scope must be", "Fix the argument as the message says and retry."),
    ("DIALOG_WAITING", r"did not close within|No refresh detected|dialog", "A Desktop dialog is waiting: call doctor(windows=True) to see it."),
    ("PAGE_NOT_SHOWN", r"PAGE_NOT_SHOWN", "Check that Desktop is on Report view (desktop window screenshot) and has this "
     "page: page(action='list'). If the page was just added, reopen the report."),
    ("SLICER_NOT_SET", r"SLICER_NOT_SET", "Take a screenshot of the page: a dialog or another visual may cover the slicer. Then retry."),
    ("VIEW_NOT_READY", r"Report view not found|Page canvas not found", "Switch Desktop to Report view (or wait for it to finish loading) and retry."),
    ("NOT_FOUND", r"(Page|Visual|Measure|Column|Table|Backup|Role|Field|Undo point|Relationship) not found|No open report matches|not found:|No item |has no partition", "List what exists: list_pages / list_visuals / describe_model."),
    ("DAX_ERROR", r"DAX_ERROR|Calculation error|MdxScript|cannot be found or may not be used|syntax|The expression|DAX|semantic error|Query \(\d+, \d+\)", "Check names with describe_model and test with validate_dax / run_dax_query."),
    ("PROJECT_LOCKED", r"PROJECT_LOCKED", "Another AI app or window is editing this report: finish there, or wait two minutes."),
    ("BAD_ARGUMENTS", r"unexpected keyword argument|missing \d+ required", "Fix the arguments as the message says and retry."),
    ("FILE_LOCKED", r"FILE_LOCKED|being used by another process|Access is denied|PermissionError|WinError 32|WinError 5", "Close other programs using the file (OneDrive sync, editors), then retry."),
    ("SCHEMA_INVALID", r"schema", "Fix the values the message names and try again; validate_report() checks the whole report."),
    ("TOOL_MISSING", r"not found on PATH|not installed", "Run doctor() to see what to install."),
    ("WINDOWS_ONLY", r"needs Windows", "PowerBI-Bridge only works on Windows with Power BI Desktop."),
]


def _modern(text: str) -> str:
    """Old single-purpose tool names in a message -> the tool calls the AI apps actually see."""
    try:
        from .tools import modernize
        return modernize(text)
    except Exception:   # tools not built (e.g. a unit test importing errors alone)
        return text


def explain(e: BaseException) -> str:
    msg = str(e).strip() or type(e).__name__
    if msg.startswith("["):
        return _modern(msg)   # already explained
    lead = re.match(r"([A-Z_]{4,}):", msg)   # a message that names its own code wins
    for code, pat, step in sorted(RULES, key=lambda r: not (lead and r[0] == lead.group(1))):
        if (lead and code == lead.group(1)) or re.search(pat, msg, re.I):
            msg = re.sub(r"^" + code + r":\s*", "", msg)
            return _modern(f"[{code}] {msg}\nNext step: {step}")
    return _modern(f"[ERROR] {msg}\nNext step: read the message above; if it looks like a PowerBI-Bridge problem "
                   "rather than a problem with the request, run doctor().")


def wrap_tools(mcp, on_error=None, on_start=None, on_end=None) -> int:
    """Make every registered tool async and run it on the lane (lane.py) with a deadline, so the server keeps
    answering while Power BI Desktop is slow or stuck, and make failures come back as explained errors.
    on_start runs before every call, on_error (with the exception) after a failed one, before the error is
    explained, on_end after every call. They run on the lane thread with the call, so a call given up after its
    deadline still cleans up after itself whenever it really ends. Calls that run beside the lane (status, doctor,
    model work while a call is stuck) skip them: that state belongs to the call on the lane."""
    from . import lane
    n = 0
    for tool in mcp._tool_manager.list_tools():
        fn = tool.fn
        if getattr(fn, "_explained", False) or inspect.iscoroutinefunction(fn):
            continue

        def make(f, tool_name):
            def body(a, k):
                if on_start:
                    on_start()
                try:
                    return f(*a, **k)
                except Exception as e:
                    note = None
                    if on_error:
                        try:
                            note = on_error(e)
                        except Exception as cleanup:   # never hide the real error behind a cleanup failure
                            note = f"(Cleanup after the error also failed: {str(cleanup)[:200]})"
                    raise RuntimeError(explain(e) + (f"\n{note}" if note else "")) from e
                finally:
                    if on_end:
                        try:
                            on_end()
                        except Exception:
                            pass

            def beside_body(a, k):
                try:
                    return f(*a, **k)
                except Exception as e:   # on_error is not run: it would undo the lane call's edit
                    raise RuntimeError(explain(e)) from e

            @functools.wraps(f)
            async def wrapped(*a, **k):
                try:
                    return await lane.run_async(lambda: body(a, k), tool_name, k,
                                                beside_fn=lambda: beside_body(a, k))
                except (lane.LaneBusy, lane.LaneTimeout) as e:
                    raise RuntimeError(explain(e)) from e
            wrapped._explained = True
            return wrapped

        tool.fn = make(fn, tool.name)
        tool.is_async = True
        n += 1
    return n
