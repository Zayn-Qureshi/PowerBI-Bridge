# Findings, 2026-12-10 (all 8 improvements now coded and tested on copies; not built yet)

Tested on temp copies of a real report, Power BI Desktop 2.156.951.0 (July 2026, MSI).

## Power BI Desktop Bridge (Microsoft, built into Desktop)
- Named pipe `\\.\pipe\pbi-desktop-bridge-{PBIDesktop pid}`, one per open window, local only.
- JSON-RPC 2.0, framed with `Content-Length: N\r\n\r\n` + body. No auth needed.
- One operation at a time. While another client holds the pipe, opening it fails with WinError 231 (busy); retry.
- Setting: Options > Security > Desktop Bridge, on by default. Policy: HKLM\SOFTWARE\Policies\Microsoft\Power BI Desktop, DesktopNamedPipeBridge.
- Methods (`bridge.manifest`):
  - `application.state.get/v1` -> {currentFilePath, hasUnsavedChanges}
  - `file.reload/v1` {reloadModelDefinition: bool}, which is REQUIRED in practice
  - `report.snapshot.capture/v1` {pageId, scale}
- Error when busy loading: code -32502 HostNotReady, retryable, retryAfterMs 2000.

## Results
| Test | Result |
|---|---|
| Edit PBIR files while open, then `file.reload/v1` {reloadModelDefinition:false} | 0.7–1.4 s; canvas went from 10 to 11 visuals within 1 s; page rename showed |
| Unsaved live TOM measure across a report-only reload | KEPT |
| Unsaved live TOM measure across a full reload (true) | LOST. Never use a full reload unless saved first |
| Save (title-bar Save button, UIA invoke) after the reload | Files keep the new visual and the measure |
| hasUnsavedChanges | false after a TOM measure alone; true after the reload. Not a reliable signal for TOM edits |
| report.snapshot.capture/v1 | NullReferenceException every time (with or without scale). Use the PrintWindow capture instead |
| Focus | Reload usually takes no focus; sometimes briefly |

## Background / focus tests (earlier the same day)
- Launching PBIDesktop.exe with STARTUPINFO SW_SHOWNOACTIVATE: usually no focus. Once, while the user was idle, the splash screen took focus for 1.8 s.
- WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS=--disable-features=CalculateNativeWinOcclusion: hung on the splash screen. Do not use it, and it is not needed.
- Desktop keeps rendering while occluded; PrintWindow captures are current.
- UIA invoke/select (Save button, view tabs) pulls Desktop to the front. A guard that calls AttachThreadInput + SetForegroundWindow(user's window) + HWND_BOTTOM gave focus back in 0.1–0.4 s.
- Close via WM_CLOSE: 3–4 s, no focus.
- Closing without saving drops live model changes silently. Always save before closing.

## Planned design (when building)
1. Report edits while Desktop is open:
   - check the pipe;
   - if hasUnsavedChanges, save first (Save button) so the user's manual edits reach disk;
   - write the files;
   - file.reload/v1 {reloadModelDefinition:false};
   - wait for the canvas;
   - save.
2. Fallback to close/reopen when there is no pipe (older Desktop, or disabled by policy).
3. Accuracy first. Taking the screen is fine when a step needs it (hover/click). No repeated reopens for minor edits.

# Next build: agreed improvements (2026-12-10, all approved; do not build or package until the user says)
1. Data check: run each visual's own query; flag "No data", errors and blanks, and values that don't match the measure.
2. Never lose work:
   - always save before closing (closing without a save silently drops live model edits);
   - check hasUnsavedChanges before touching files, and save the user's manual edits first.
3. One undo for model and report together: a single checkpoint for both.
4. Reload instead of reopen: pipe file.reload/v1 {reloadModelDefinition:false}, with close/reopen as the fallback (see above).
5. Smarter screenshot waiting:
   - detect when the animation ends instead of hitting the limit; do NOT skip animated visuals;
   - a full animation check: smooth (fps, dropped frames), it ends (CPU idle), the final state is correct (matches the data), it replays correctly after a slicer or filter change.
6. Focus guard: when Desktop takes the foreground during steps that don't need the screen, give it back to the user's window. Taking the screen is fine when a step really needs it.
7. doctor: Desktop version, and whether the reload pipe is available or disabled by policy.
8. Lock so two AI apps can't edit the same report at once.

Dropped: Microsoft report-authoring CLI/validator (user: not worth the extra hassle).

# More findings while coding (2026-12-10)

## Reload limits (important)
| Case | Reload result |
|---|---|
| Measure CHANGED via TOM, saved, then reload | OK; the change is kept and is in the TMDL |
| Measure ADDED via TOM, saved, then reload (report-only or full) | FAILS: "Could not add Measure ... already exists" |
| Measure DELETED via TOM, saved, then reload | FAILS: "Measure object with ID ... does not exist" |
| Setting LineageTag on the new measure | does not help |
| After a failed reload | Desktop keeps its previous state (no dialog); every later reload fails until Desktop reopens |

Design that follows: remember the model's object names when Desktop loads the files (`tom.structure`). Before a report
edit, compare: same names -> reload (about 1-5 s); objects added/removed -> save, close, edit, reopen once (then reload
works again). A failed reload falls back to close (without saving: the work was saved just before) + reopen.

## Other
- Desktop 2.156 window titles no longer end with " - Power BI Desktop"; the main window is picked as the largest window.
- Switching to Table view and back does NOT replay entrance animations; a page switch or a report-only reload does.
- After a reload, custom visuals: clear (about 1 s), nothing new for 2-3 s while loading, then animate. Watches must wait
  for 3.5 s of stillness, not 1.5 s.
- Findings from the animation check on custom visuals: an animated KPI visual and a 3D map play their entrance animation twice on
  load; the 3D map animates 4.6 s + 3.2 s with a freeze; an animated chart animates 1.7 s once.
- Clicking a slicer value and clicking it again restores the selection, but Desktop then reports unsaved changes.
- A model snapshot (.bim) converts to TMDL (TmdlSerializer) almost exactly like Desktop's files: only the database name
  and explicit dataType lines on calculated columns differ. Keep Desktop's own database.tmdl when restoring.
- Screen-reader tree: a broken visual's container name contains "Visual error: ..."; an empty card shows "(Blank)";
  table rows are DataItem elements with class "row" (first cell is a selection prefix; conditional-format cells end with
  " Additional Conditional Formatting"); the Total row starts with "Total". Charts expose category labels, not values.
- Focus guard: the user's choice is detected from a mouse button or Alt/Win held at the moment Power BI came forward;
  giving focus back must not wait on Power BI's thread (it can be busy for seconds). Power BI in front during an open,
  two reload edits and a save: about 6 s in total (was about 50 s).
- Slicer value clicked and clicked again: Desktop reports unsaved changes, but a save afterwards changes no file
  (byte-identical), so the animation check's slicer test cannot leak a selection into the files.
- With no dialog open, the report window contains no nested dialog windows; the save prompt is its own top-level
  window, so dialog answering never touches report-window buttons and still answers the real prompt.
- Undo of a deleted import column: the column comes back in the model but EMPTY (Desktop's data cache does not have
  it). undo_to now refreshes the tables that the undo brought back (verified: 3000 values again) and saves.
