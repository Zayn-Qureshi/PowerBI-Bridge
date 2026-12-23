# PowerBI-Bridge

MCP server that lets Claude control Power BI Desktop: the live model (TOM/ADOMD), the report files (PBIR in a .pbip project) and the Desktop window.

Works with Claude (Desktop and Code), Codex, Antigravity, Cursor, VS Code, Windsurf and Gemini CLI. Windows only.

## Download

Get `PowerBI-Bridge-<version>.mcpb` (Claude Desktop) or `PowerBI-Bridge-<version>-windows.zip` (every other AI app)
from the [Releases](https://github.com/Zayn-Qureshi/PowerBI-Bridge/releases) page. `SHA256SUMS.txt` lists their
hashes; check a download with `Get-FileHash <file>` (PowerShell) or `sha256sum -c SHA256SUMS.txt`.

## Build from source

```powershell
py -3.12 -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt
.venv\Scripts\python.exe get_libs.py       # Microsoft's Analysis Services DLLs from nuget.org into lib\
.venv\Scripts\python.exe tests\run_tests.py          # tests on a temp copy of tests\sample (made-up data)
.venv\Scripts\python.exe tests\run_tests.py --part=1/4   # a quarter of them; run 1/4 to 4/4 side by side
.venv\Scripts\python.exe tests\run_tests.py --live   # also opens the copy in Power BI Desktop
.venv\Scripts\python.exe build.py          # dist\: exe folder, .mcpb, zip, SHA256SUMS.txt (the built exe is smoke-tested)
```

**CI/CD (GitHub Actions).** `ci.yml` runs on every push and pull request: lint, the self-test (the model engine
loads and all tools register) and the offline tests on the sample project. `release.yml` runs when a tag like
`v1.0.1` is pushed: it checks the tag matches `pbi_bridge.__version__`, builds, smoke-tests the exe and publishes the
packages with `SHA256SUMS.txt` as a GitHub release. Run it by hand to only build and download the packages.

To release: set `__version__` in `pbi_bridge/__init__.py`, commit, then `git tag v<version>` and `git push --tags`.

## Install and upgrade

1. Double-click `PowerBI-Bridge-<version>.mcpb` (or Claude > Settings > Extensions > Install) and confirm.
2. **Fully quit Claude** from the system tray (right-click the icon > Quit), then start it again. Closing the window is not
   enough: the old server keeps running until Claude really exits.
3. Ask Claude to run `doctor`. It checks Power BI Desktop (Store or installer version), .NET, the analysis libraries,
   the Desktop language, display scaling, the project folder (OneDrive, long paths) and the optional Node / pbiviz / git,
   and says how to fix anything that is missing.

### Install for a new user (one click)

Unzip `PowerBI-Bridge-<version>-windows.zip` and double-click `PowerBI-Bridge.exe` (or `Install.cmd`), then click
**Install**. That:

- installs PowerBI-Bridge for this Windows user (no admin rights) in `%LOCALAPPDATA%\PowerBI-Bridge\app`,
  with Start menu and desktop shortcuts and an entry in Settings > Apps (with Uninstall);
- adds it to every AI app it finds: **Claude Desktop**, Codex, Antigravity, Cursor, VS Code, Windsurf, Gemini CLI.
  No extension or config file to set up by hand: just restart those apps.

Claude Desktop gets it through its config file. If PowerBI-Bridge is already installed in Claude as an extension
(`.mcpb`), that is kept and the config entry is skipped (a duplicate is removed), so the tools never show up twice.
The stand-alone Claude Code command line is added automatically only on a PC without Claude Desktop (Claude Code in
the Claude app already gets it); otherwise click **Add** on the AI apps page.
An AI app installed later: open PowerBI-Bridge > AI apps > **Add**.

### Control panel

Double-click `PowerBI-Bridge.exe` (or the **PowerBI-Bridge** entry in the Start menu, added on first install) to open
the control panel. It needs no AI app:

- **Overview:** open reports, which AI apps have PowerBI-Bridge, setup status, projects found.
- **AI apps:** add or remove PowerBI-Bridge per app (Codex, Antigravity, Cursor, VS Code, Windsurf, Gemini CLI, Claude Code).
- **Setup check:** the same checks as `doctor`, each with a fix.
- **Reports:** every .pbip project on this PC; open it in Desktop, or save and close it.
- **Backups:** the report backups of a project; restore one (the current state is backed up first).

AI apps start the same exe with a piped input stream and get the MCP server instead; `--serve` forces the server and
`--panel [page]` forces the panel.

### Other AI apps (Codex, Antigravity, Cursor, VS Code, Windsurf, Gemini CLI, Claude Code)

PowerBI-Bridge is a standard MCP server, so any app that supports local (stdio) MCP servers can use it.
Unzip `PowerBI-Bridge-<version>-windows.zip` (or use `dist\PowerBI-Bridge\`), then run:

```powershell
.\PowerBI-Bridge.exe --install                  # every supported app found on this PC
.\PowerBI-Bridge.exe --install codex,antigravity # only these
.\PowerBI-Bridge.exe --uninstall                 # take it out again
```

`--install` copies the program to `%LOCALAPPDATA%\PowerBI-Bridge\app` and adds it to each app's MCP config, after
backing the config up (`*.backup-<time>`). Restart the app afterwards.

| App | Config file | Notes |
|---|---|---|
| Codex (CLI, app, VS Code extension) | `~\.codex\config.toml` | all tools; tool timeout raised to 600 s (report edits reopen Desktop); passes the Windows variables the server needs |
| Antigravity | `~\.gemini\antigravity\mcp_config.json` | all tools (26, well under Antigravity's 100-tool limit) |
| Cursor | `~\.cursor\mcp.json` | all tools |
| VS Code (Copilot agent mode) | `%APPDATA%\Code\User\mcp.json` | all tools; comments in that file are not kept (a backup is) |
| Windsurf | `~\.codeium\windsurf\mcp_config.json` | all tools |
| Gemini CLI | `~\.gemini\settings.json` | all tools |
| Claude Code (stand-alone CLI) | `claude mcp add --scope user` | only with `--install claude-code`; inside the Claude app it comes from the .mcpb |

**Tools.** 26 tools, most with an `action` (for example `visual(action='add', ...)`), so every app gets everything
without hitting tool limits, and each chat carries less tool text (about 34,000 characters of tool descriptions).

The report must be saved as a Power BI Project (.pbip) with the PBIR format for the report tools.
Windows SmartScreen or antivirus may warn about the unsigned exe on first start; allow it once.

`lib\` holds the Analysis Services client DLLs that are bundled into the exe (`get_libs.py` downloads them; they are not in the repository). `manifest.json` is regenerated from the live tool list on every build.

## Check reports automatically

`PowerBI-Bridge.exe --check <folder or .pbip>` checks Power BI projects from their files. It needs no Power BI Desktop
and changes nothing, so it can run on GitHub for every pull request. Copy
[examples/check-reports.yml](examples/check-reports.yml) to `.github/workflows/` in the repository with your reports
(from version 1.5.0).

| Fails the check | Only a warning or suggestion |
|---|---|
| Unfinished merges, invalid JSON, files that break Microsoft's report format | R and Python visuals |
| Model files (TMDL, `model.bim`) that Microsoft's own library refuses | Model keywords newer than that library |
| A measure defined twice | Overlapping visuals, saved slicer selections, contrast |
| Visuals or filters that use a table, column or measure the model does not have | Alt text, descriptions, number formats |
| | Links to deleted tooltip or drillthrough pages |

- Options: `--fail-on warning` (warnings fail too), `--all` (show suggestions), `--json`.
- Exit code: 0 passed, 1 problems found, 2 a project could not be checked (for example no project found, or the old
  PBIR-Legacy format).
- **Not checked:** DAX formulas and data (they need the running model), `.pbix` files, and fields of a report that uses
  a published model.
- What it had to leave out, such as the format check without internet, is always listed as a note.

## Files

| File | What it does |
|---|---|
| `pbi_bridge/tools.py` | The 26 tools AI apps see: routes each (tool, action) to a function below |
| `pbi_bridge/server.py` | Core tools: connection, model edits, report edits, Desktop open/save/close/reload, undo timeline |
| `pbi_bridge/extra.py` | Desktop helpers, custom visuals, saved state, screenshots and interaction, formatting, model helpers, review |
| `pbi_bridge/datacheck.py` | `check_report(action='data')`: every visual's numbers vs the model and the screen |
| `pbi_bridge/update.py` | Check for updates: the latest GitHub release vs this version |
| `pbi_bridge/register.py`, `panel.py`, `panel_ui.py` | Adding it to AI apps, install/uninstall, the control panel |
| `pbi_bridge/perf.py`, `slow.py` | `performance_audit`: timings, why a visual is slow, animation measuring and lint |
| `pbi_bridge/copilot.py` | `check_report(action='copilot')`: names, descriptions and links an AI depends on |
| `pbi_bridge/star.py` | `check_report(action='star_schema')`: facts, dimensions, and links that do not fit |
| `pbi_bridge/design.py` | Design checks for `review_report`, `auto_layout` templates, `edit_report` |
| `pbi_bridge/quality.py` | Review checks for alt text, R/Python visuals, measure descriptions and number formats |
| `pbi_bridge/check.py` | `--check`: projects from their files alone, for GitHub and other build servers |
| `pbi_bridge/templates.py` | Starter code for custom visuals (follows the smooth-animation rules) |
| `pbi_bridge/doctor.py` | Setup checks |
| `pbi_bridge/errors.py` | Turns errors into `[CODE] message` + next step |
| `pbi_bridge/tom.py` | Live model: connection, model edits, TMSL (`"database": "current"` allowed), refresh, cache clearing |
| `pbi_bridge/report.py` | PBIR report files: pages, visuals, filters, backups, validation |
| `pbi_bridge/desktop.py` | Desktop window: find/open/save/close, popups, canvas location, Desktop Bridge (reload, snapshots), window capture (PrintWindow), clicks |

## New in 1.8.0

- **Is my model a star schema?** `check_report(action='star_schema')` sorts the tables into facts (what happened) and
  dimensions (who, what, where, when) and says in plain words what does not fit: links between two fact tables,
  many-to-many and two-way links, snowflakes, descriptions repeated in a fact table, facts without a date table and
  tables without a link. With the report open it also finds rows whose key has no match, which show up as (Blank).
  It works on the saved files too, and changes nothing.
- Fixed: **two open reports with the same name** could be mixed up, so that saving, closing or editing one of them could
  reach the other. Reports are now told apart by their file. A name that fits two open reports is refused (give the port
  instead, `status()` lists port and file), and so is an edit when Desktop does not say which file it has open.
- Fixed: after opening a report, a new report with unsaved work, or one that was still opening, could be closed as a
  blank window.
- Fixed: `check_report(action='copilot')` said that a model has no date table when the table was not marked as one and
  not called "Date" or "Calendar".

## New in 1.7.0

- **Why a visual is slow:** `performance_audit` now takes the slowest visuals apart. It names the value and the measure
  that cost the time, also when that measure sits inside another one, and the likely cause in its DAX, with a fix.
  Timings now include the filters that apply to the visual.
- **Ready for Copilot?** `check_report(action='copilot')` finds missing descriptions, descriptions longer than the 200
  characters Copilot reads, unclear or repeated names, visible key columns, dates stored as text and unlinked tables.
- **Works better while Power BI is closed:** `describe_model` reads tables, columns, measures and relationships from the
  saved files, and errors say what is still possible without Power BI.
- Undo points say what the edit did, for example "visual delete: 'Sales by product' on Overview".
- `check_report(action='data')` and `filter(action='list')` show the condition of each filter, such as
  `Sales[Region] IN {"West"}`. A hidden filter is a common reason for a number that looks wrong.
- `auto_layout` puts a few cards and slicers in one row instead of stretching them, and really keeps to the 8 px grid.
- `visual(action='add')` takes `alt_text` and says where the visual went; fields are listed the way they are typed.
- Fixed: a hover picture cut off tooltip pages that reach outside the visual or the page, or was taken before their
  values had loaded. Hidden pages are found by name.
- `tests/evals`: everyday requests for an AI, to see where it gets errors or wastes steps.

## New in 1.6.1

- Fixed: `edit_report` saved an undo point for every step, so one long change could push older undo points, or its own
  starting point, out of the 40 that are kept. A change now takes one undo point, however many steps it has.
- Fixed: the arrow of a drillthrough page's back button shrank to a dot in reports whose theme adds padding.

## New in 1.6.0

- **Tooltip pages:** `page(action='tooltip', page='Region tooltip')` makes a small page that pops up when a chart is
  hovered; `format_visual(tooltip_page='Region tooltip')` chooses it for a chart. Custom visuals that cannot show
  tooltip pages are refused with the reason.
- **Drillthrough pages:** `page(action='drillthrough', page='Region details', fields=['Sales[Region]'])` makes a detail
  page that readers open by right-clicking a data point, with a back button. The answer lists the visuals it can be
  reached from.
- Existing pages can be turned into one, and back with `page(action='normal')`. Deleting a tooltip page sets the charts
  that used it back to Power BI's own tooltip.
- `check_report` and `--check` warn about links to deleted pages, and about drillthrough pages nobody can reach.
- Fixed: a copied page kept the filter names of the original, which have to be unique in a report; its groups and
  visual interactions now belong to the copy's own visuals.
- Fixed: `auto_layout` without a template stretched buttons to the size of a chart, and so did the phone layout.

## New in 1.5.0

- **More checks in `check_report` review**
  - R and Python visuals, and custom visuals that draw with R. Microsoft
    [retires them in May 2027](https://learn.microsoft.com/en-us/power-bi/connect-data/desktop-python-visuals): they
    stop working in published reports, also in those published earlier. Adding one now gives a warning.
  - Visuals without alt text, which screen readers cannot describe, or with more than Power BI's 250 characters.
  - Measures without a description, and number measures without a number format.
- **Set alt text:** `format_visual(alt_text='...')`.
- **Check reports on GitHub:** `PowerBI-Bridge.exe --check <folder>` checks Power BI projects from their files, without
  Power BI Desktop. See [Check reports automatically](#check-reports-automatically).
- Fixed: the review said a field was "not in model" when its name has letters like ö or é, and did not notice a table
  that was deleted or renamed. It now also looks at filters and formatting.
- Fixed: the format check stopped with an error on a damaged `pages.json` or `page.json` instead of naming the file.
- Fixed: a save right after several model changes could leave the last measures out of the files and still be reported
  as confirmed. Every save now compares the measures in the files with the open model, saves again if some are missing,
  and says so if that did not help.
- Fixed: a double-click on the safe mode button switched it on and straight off again.

## New in 1.4.0

- **Automatic undo:** if an edit would break Microsoft's report format, it is undone at once and the AI is told what
  was wrong (`[SCHEMA_INVALID]`). Problems that were already in the report never block an edit. Without internet the
  check can be skipped; the result then says so.
- **Safe mode:** AI apps can look at and check your reports but not change, save or refresh them. Turn it on in the
  PowerBI-Bridge window > Overview, or with `PowerBI-Bridge.exe --safe-mode on`. It works at once, no restart needed.
  For one AI app only, set `PBI_BRIDGE_SAFE_MODE=1` in that app's MCP settings. It limits PowerBI-Bridge, not what an
  AI app can do to your files with its own tools.
- **Backup ways to work Power BI Desktop's window:** page tabs, ribbon buttons and slicer items are each found in more
  than one way, so a Desktop update that changes one of them is less likely to break the bridge. Page switches and
  slicer clicks are now checked; if Desktop did not follow, you get `[PAGE_NOT_SHOWN]` or `[SLICER_NOT_SET]` instead
  of a result from the wrong page or selection.
- Fixed: pressing Desktop's own Refresh button. The bridge pressed the frame around the button, so the click was often
  lost (1.3.0 blamed Desktop for this). It is only used for sources that need a sign-in.
- Fixed: a page named like one of Desktop's own tabs ("Home", "Theme") could be mixed up with that tab.
- Fixed: the animation check skipped its slicer test on current Desktop versions.
- Fixed: TMSL commands sent as JSON text were refused before they ran.
- Fixed: a command sent as a DAX query could change the model without an undo point. It is now refused.

## New in 1.3.0

**Refresh works, and is much faster**
- In 1.2.0, a refresh after a report edit could wait up to 15 minutes and fail: Power BI Desktop (December 2026) can
  no longer refresh once its files were reloaded in place. The bridge now saves and reopens the report first.
- Data is loaded directly instead of through Desktop's Refresh button, which often ignored the click. In our test,
  changed CSV and Excel files refreshed in about 1 second instead of 33. A missing file is reported at once and the
  old data is kept.
- New Power Query tables load, and their data is still there after saving and reopening.
- Sources that need a sign-in (SQL Server, SharePoint and others): Desktop's own Refresh is pressed so it can ask
  you. This was not tested with a real sign-in yet.
- If you press Refresh in Desktop yourself after the AI edited the report and nothing happens: save, close and open
  the report, or ask the AI to refresh.

**Faster**
- Screenshots of pages and visuals come from Power BI Desktop's own renderer: about 1.6-2.7 seconds a page, with
  slicer selections and cross-filters as shown. A minimized Desktop is captured from its window as before.
- Adding, changing or deleting measures no longer makes the next report edit close and reopen Desktop. Tables,
  columns, relationships and roles still do.
- Shorter tool descriptions: about 1,000 fewer tokens per message.

**Fixes**
- New relationships can be used at once, without a refresh.

## New in 1.2.0

**Never stuck, and ready for Desktop updates**
- Every call has a time limit, and the bridge keeps answering while one runs. If Power BI Desktop stops
  responding, the call returns `[DESKTOP_UNRESPONSIVE]` with the step it stopped at; model queries and changes,
  `status`, `doctor` and closing Desktop keep working meanwhile. Slow DAX queries end with `[QUERY_TIMEOUT]`.
- `doctor` and `status` warn when Power BI Desktop is newer than the tested version, or a project uses newer report
  file formats. `PowerBI-Bridge.exe --compat-check` checks every part of the bridge against your Desktop on a
  sample report in about 2 minutes. Tested with Power BI Desktop December 2026 (2.161.851.0).

**Fixes**
- Deleted or undone measures no longer come back after Desktop saves or reloads.
- Renaming a measure, column or table updates the visuals and measures that use it.
- Invalid DAX, unknown fields, visual types and colours, duplicate page names and text values in number filters are
  refused before anything changes; filter values that match no data get a warning; a failed edit leaves nothing
  behind.
- Changing a page colour keeps its background image; backups include images and custom visuals.
- `power_query set` and calculated-table updates work again.
- Dropdown slicers can be clicked (`interact`), also in the December 2026 Desktop.
- Dashboard and focus layouts keep every visual on the page and give tables room.
- Screenshots no longer wait on visuals that never stop moving, and leave out the page tabs; hover shots show the
  visual and its tooltip; the mouse pointer is put back after clicks and hovers.
- `--compat-check` and live tests take their test copies off Desktop's Recent list. While another Power BI Desktop
  is open the list can't be changed, so the next run with Desktop closed removes them.
- New error codes: `NAME_CONFLICT`, `AMBIGUOUS_PATH`, `BAD_QUERY`, `INVALID_ARGUMENT`, `NEEDS_REFRESH`.

## New in 1.1.0

- **Check for updates** button in the control panel: says whether a newer release is on GitHub and opens its
  download page. See [Updates](#updates).

## What's in 1.0.0

**26 tools; related functions are combined behind an `action`:**

  | Tool | Actions |
  |---|---|
  | `status`, `connect`, `doctor`, `describe_model`, `run_dax_query`, `edit_report`, `performance_audit` | (unchanged) |
  | `project` | find, set |
  | `desktop` | open, close, save, reload, refresh, go_to_page, click_button, dismiss_popups, cleanup, publish |
  | `screenshot` | page (default), visual, window, gif |
  | `interact` | click_slicer, hover, click |
  | `dax` | validate, test, profile, dependencies, profile_measures |
  | `measure` | create, time_intelligence, color, number_format |
  | `table` | calculated, import, date, add_column, calculated_column, hierarchy, calculation_group, profile |
  | `power_query` | get, set, set_shared |
  | `relationship` | create, update, suggest |
  | `role` | create, test |
  | `model` | set_property, delete, tmsl, snapshots, document |
  | `page` | list, add, update, delete, duplicate, reorder, background, auto_layout, mobile_layout |
  | `visual` | list, types, get_json, set_json, add, add_textbox, set_fields, remove_field, change_type, move, delete |
  | `format_visual` | format (default), color_by_measure, style_slicer |
  | `filter` | add, list, remove, saved_state, reset_state |
  | `theme` | apply, from_image |
  | `backup` | timeline, undo, list, rollback, diff, git_commit |
  | `custom_visual` | list, install, build, dev_loop, scaffold |
  | `check_report` | review (default), data, layout, validate, image_measures |


A wrong or missing argument returns `[BAD_ARGUMENTS]` with what that action takes. The combining layer is
`pbi_bridge/tools.py`.

**Live editing without reopening**
- Model edits (measures, tables, relationships, roles, Power Query, TMSL) go live into the open report.
- Report edits (pages, visuals, filters, themes) are written to the .pbip files and reloaded into the open Desktop in
  seconds through Power BI Desktop's built-in Desktop Bridge. Desktop's own unsaved work is saved first, and every save
  is confirmed on disk. Desktop is only reopened when model objects were added or removed since it loaded the files.
- `edit_report(steps=[...])` applies many edits in one round, validates them and can screenshot the page.
- Power BI stays behind your windows while the bridge works; only `interact` (clicks, hovers) brings it forward.

**Never lose work**
- Closing without saving is refused when Desktop has unsaved changes (`force` to override).
- One undo for model and report: `backup(action='timeline')` lists undo points, `backup(action='undo')` brings both
  back in one step (tables and columns it brings back are refreshed). The undo itself can be undone.
- A lock file stops two AI apps from editing the same project at once (`PROJECT_LOCKED`).

**Checking the result**
- `check_report(action='data')`: runs every visual's query with its filters and saved slicer selections; explains empty
  visuals (no rows in the model, filters remove everything and which, blank measure); with the report open, compares
  what Desktop shows (errors, (Blank) cards, table/matrix/card values and totals) with the model.
- Page and visual screenshots are rendered by Power BI Desktop itself through its Desktop Bridge (no window capture,
  so other apps, the filter pane and page tabs never appear), and wait for each visual to settle; a visual that never
  stops moving is named. A minimized Desktop, or one without the bridge, is captured from its window instead.
  Also GIF recording, hover, click and slicer clicks.
- `check_report` review: layout, text contrast (WCAG AA), font and colour consistency, grid alignment, saved slicer
  selections, alt text, R/Python visuals, measure descriptions and number formats. `action='copilot'` checks the
  model's names and descriptions for AI, `action='star_schema'` its tables and links. `auto_layout` templates on an 8 px grid; mobile layout.

**Speed and animations**
- `performance_audit`: every visual's query time (cold and warm) and why the slowest ones are slow, model weight (biggest and highest-cardinality
  columns, unused columns, auto date tables, two-way filters) and page weight.
- Animation check (`animation_visuals=[...]`): loading vs animation, length, smoothness, freezes, animations that play
  twice, flickers, whether it ends the same each time, idle CPU, and a slicer test (animates to the new data; the
  slicer is restored afterwards).
- Custom visuals: scaffold (basic, d3, three), build, install, dev loop. Templates follow smooth-animation rules, and
  the build lints the source for endless loops and layout animations.

**Setup and troubleshooting**
- Control panel (Start menu): connection status per AI app, Add/Update/Remove, "Copy MCP JSON" for any other app,
  reports, backups, doctor. Installs like an app (shortcuts, Settings > Apps uninstall).
- `doctor` / `--doctor`: Power BI Desktop (Store or MSI) and whether it can reload without reopening, .NET, libraries,
  language, display scaling, project folder, AI apps. Errors start with a code and say the next step.
- `--compat-check`: opens a bundled sample report (a temp copy, never one of yours) and checks every part of the
  bridge against the installed Power BI Desktop: model engine, DAX, live measure undo, report edits with reload,
  validation, screen numbers, screenshots, page switching behind your windows, hover, clicks and slicers (about
  2 minutes, pass/fail with timings). `doctor` and `status` warn when Desktop is newer than the version the
  bridge was tested with (or checked with on this PC), and when a project uses newer report file formats.
- No call can freeze the bridge: each runs with a time limit. If Desktop stops answering, the call returns
  `[DESKTOP_UNRESPONSIVE]` naming the step it stopped at; until that call ends, calls that could race it get
  `[DESKTOP_BUSY]`, while model queries and changes, `status`, `doctor` and closing Desktop keep working.
  Slow DAX queries are cancelled by the engine (`[QUERY_TIMEOUT]`).
- `.pbix` reports get a two-step guide to save them as `.pbip`.
- Dialog and ribbon buttons are also matched in German, French, Spanish, Italian, Portuguese and Dutch.
- Exe: `--version`, `--help`, Windows file properties; the build smoke-tests the exe and writes `SHA256SUMS.txt`.

## Known risks

| Risk | How it is handled |
|---|---|
| A monthly Desktop update renames UI parts (`visualContainerHost`, `reportView.html`) or ribbon labels | `doctor`/`status` warn on an untested Desktop version; `--compat-check` shows which part broke; time limits stop hangs; model, DAX and .pbip tools do not depend on the screen |
| PBIR schema version change | `doctor` names file formats newer than the tested ones; `validate_report(check_schemas=True)`; schema versions are read from the project |
| Desktop in another language | Translated labels and AutomationId matching; refresh loads the data through the engine |
| OneDrive or antivirus locks a file during a write | Retries with backoff, then `FILE_LOCKED` |
| Very long or non-English folder names | Long-path prefix on file reads and writes |
| Two AI apps (or windows) edit the same project | Lock file for report and model edits, `PROJECT_LOCKED` |
| Credentials, privacy-level or gateway prompts during refresh | `refresh_data` presses Desktop's own Refresh so it can ask, and lists waiting dialogs; `doctor(windows=True)` |
| Unsigned exe flagged by SmartScreen | Folder build; allow once (code signing would remove the warning) |
| A git repository above the project folder | `git_commit_project` only commits where the repository root is the project folder |
| Large models: slow queries, memory | Row caps and query timeouts in the live-model tools |
| Desktop Bridge turned off by policy, or an older Desktop | Report edits fall back to close, edit, reopen; `doctor` says so |

## Updates

In the control panel, click **Check for updates** on the Overview page. It asks GitHub for this project's latest
release (one request to `api.github.com`, carrying nothing about you or your PC) and, if there is a newer version,
shows a button to its download page. Nothing is checked automatically, and nothing is downloaded or installed for
you. To update: download the new zip and run Install (Claude Desktop: the `.mcpb`), then restart your AI apps;
settings, backups and reports are kept.

## License

MIT, see [LICENSE](LICENSE). The packages also contain Microsoft's Analysis Services client libraries
(Microsoft.AnalysisServices, Microsoft.AnalysisServices.AdomdClient, Microsoft.Identity.Client), which are under
Microsoft's own license terms published with those packages on nuget.org. Power BI is a trademark of Microsoft; this
project is not made or endorsed by Microsoft.
