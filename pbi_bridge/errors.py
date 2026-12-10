"""Turn raw errors into '[CODE] message' plus one concrete next step, for every tool."""
from __future__ import annotations

import functools
import inspect
import re

# (code, pattern in the error text, next step)
RULES: list[tuple[str, str, str]] = [
    ("NOT_CONNECTED", r"NOT_CONNECTED|no longer open on port", "Call status() (or connect(report=...)) to connect again."),
    ("CONNECTION_LOST_DURING_SAVE", r"CONNECTION_LOST_DURING_SAVE", "Check describe_model to see whether the change landed before repeating it."),
    ("NO_DESKTOP", r"Power BI Desktop is not running|No Power BI Desktop report is open", "Open the report: open_report(pbip_path)."),
    ("MULTIPLE_REPORTS", r"Several reports are open", "Say which one: connect(report='Name')."),
    ("SAVE_FAILED", r"SAVE_FAILED", "A Desktop dialog may be waiting: doctor(windows=True) shows it. Nothing was closed or changed."),
    ("UNSAVED_CHANGES", r"UNSAVED_CHANGES", "Close with save=True (keeps the work), or force=True only if the changes should be thrown away."),
    ("PBIX_FILE", r"This is a \.pbix file", "Save it as a Power BI Project (.pbip) as the message says, then use that file."),
    ("REPORT_OPEN", r"is open in Power BI Desktop", "Use edit_report(steps=[...]) (closes, edits, reopens), or close_report() first."),
    ("NO_PROJECT", r"No project set|No \.pbip file|Not a \.pbip file", "Call find_projects() then set_project(path)."),
    ("PBIR_LEGACY", r"PBIR-Legacy|old PBIR", "In Desktop: Options > Preview features > enable PBIR, then save the project again."),
    ("DIALOG_WAITING", r"did not close within|No refresh detected|dialog", "A Desktop dialog is waiting: call doctor(windows=True) to see it."),
    ("VIEW_NOT_READY", r"Report view not found|Page canvas not found", "Switch Desktop to Report view (or wait for it to finish loading) and retry."),
    ("NOT_FOUND", r"(Page|Visual|Measure|Column|Table|Backup|Role) not found|No open report matches|not found:", "List what exists: list_pages / list_visuals / describe_model."),
    ("DAX_ERROR", r"cannot be found or may not be used|syntax|The expression|DAX|semantic error|Query \(\d+, \d+\)", "Check names with describe_model and test with validate_dax / run_dax_query."),
    ("PROJECT_LOCKED", r"PROJECT_LOCKED", "Another AI app or window is editing this report: finish there, or wait two minutes."),
    ("BAD_ARGUMENTS", r"unexpected keyword argument|missing \d+ required", "Fix the arguments as the message says and retry."),
    ("FILE_LOCKED", r"FILE_LOCKED|being used by another process|Access is denied|PermissionError|WinError 32|WinError 5", "Close other programs using the file (OneDrive sync, editors), then retry."),
    ("SCHEMA_INVALID", r"schema", "Run validate_report(); roll back with rollback_report(backup) if needed."),
    ("TOOL_MISSING", r"not found on PATH|not installed", "Run doctor() to see what to install."),
    ("WINDOWS_ONLY", r"needs Windows", "PowerBI-Bridge only works on Windows with Power BI Desktop."),
]


def explain(e: BaseException) -> str:
    msg = str(e).strip() or type(e).__name__
    if msg.startswith("["):
        return msg   # already explained
    lead = re.match(r"([A-Z_]{4,}):", msg)   # a message that names its own code wins
    for code, pat, step in sorted(RULES, key=lambda r: not (lead and r[0] == lead.group(1))):
        if (lead and code == lead.group(1)) or re.search(pat, msg, re.I):
            msg = re.sub(r"^" + code + r":\s*", "", msg)
            return f"[{code}] {msg}\nNext step: {step}"
    return f"[ERROR] {msg}\nNext step: run doctor() if this keeps happening."


def wrap_tools(mcp, on_error=None) -> int:
    """Wrap every registered tool so failures come back as explained errors."""
    n = 0
    for tool in mcp._tool_manager.list_tools():
        fn = tool.fn
        if getattr(fn, "_explained", False) or inspect.iscoroutinefunction(fn):
            continue

        def make(f):
            @functools.wraps(f)
            def wrapped(*a, **k):
                try:
                    return f(*a, **k)
                except Exception as e:
                    if on_error:
                        on_error(e)
                    raise RuntimeError(explain(e)) from e
            wrapped._explained = True
            return wrapped

        tool.fn = make(fn)
        n += 1
    return n
