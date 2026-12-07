# bl_gui — agent documentation

An AI agent looking at bl_gui usually wants to **do things**, not read
architecture. The sections below start with the CLI + Python API you
call to operate the beamline (Sections A–E), then a Layout JSON
reference (Section F), and only after that the ~600 lines of
implementation-note appendix (Sections 1–16) for when you're
refactoring the codebase itself.

---

## A. What bl_gui is

Generic PyQt5 + pvaccess motor / optics control panel for APS
beamlines. A GUI you launch on the beamline's control host, plus a
headless subpackage (`bl_gui.headless`) and a CLI (`bl-cli`) that
let an agent query the layout and drive motors without a display.

Repo: [/home/beams/AMITTONE/Software/bl_gui/](/home/beams/AMITTONE/Software/bl_gui/).
Editable install: `pip install -e .` from the repo root. The
`bl_gui` and `bl-cli` console scripts land in the current conda env.

---

## B. `bl-cli` — one-shot operations from the shell

Every subcommand accepts `--json` for machine-readable output; nonzero
exit on failure. Examples below target APS 32-ID; PV names are drawn
from `src/bl_gui/layouts/bl32id.json`.

```bash
# — layout introspection (no PVs touched) —
bl-cli layout list                       # summary of the current layout
bl-cli layout motors --name bl32id       # every motor + PV
bl-cli layout panels --name bl32id       # panel names + tab + counts
bl-cli layout actions                    # every saved CfgButton

# — one-off caget / caput —
bl-cli motor get   32ida:BraggERdbkAO    # caget -t <pv>
bl-cli motor rbv   32idbTXM:mcs2:c1:m13  # <motor>.RBV
bl-cli motor set   32idbTXM:mcs2:c1:m13  1.234
bl-cli motor wait  32idbTXM:mcs2:c1:m13  --timeout 30    # poll .DMOV

# — coordinated energy move (uses the ZP cal file) —
bl-cli energy interp 9.0                 # compute targets, no caput
bl-cli energy set    9.0 --dry-run       # report what it would move
bl-cli energy set    9.0                 # actually move every motor
bl-cli energy set    9.0 --no-regime     # ignore nano/micro; move ZP X/Y

# — pystream QGMax bridge —
bl-cli qgmax trigger                     # ask pystream to run one cycle
bl-cli qgmax status                      # is a cycle running?

# — scintillator-screen autofocus —
bl-cli autofocus --motor 32idbTXM:nf:m4 \
                 --image-pv 32idbSP1:Pva1:Image \
                 --half-range 0.5 --steps 15

# — nano / micro regime (drives the energy-move ZP X/Y skip) —
bl-cli regime get                        # 'nano' or 'micro'
bl-cli regime set micro
```

`--json` on any command emits a structured payload — motor lists,
per-row status for `energy set` (each row is
`{label, pv, target, status, reason}`), etc. Prefer it whenever
you're going to parse the output.

---

## C. Python API — `bl_gui.headless`

Same operations, importable in-process. No display, no QApplication
required.

```python
from bl_gui.headless import (
    load_layout, list_motors, list_panels, list_actions,
    caget, caget_float, caget_rbv, caput, wait_dmov,
    interp_at_energy, move_motors_to_energy,
)
from bl_gui.headless import qgmax, regime, autofocus

lay = load_layout("bl32id")              # dict; see Section F
motors = list_motors(lay)                # flat list

pos = caget_rbv("32idbTXM:mcs2:c1:m13")
caput("32idbTXM:mcs2:c1:m13", pos + 0.001)
wait_dmov("32idbTXM:mcs2:c1:m13", timeout=30)

rows = move_motors_to_energy(9.0, dry_run=True)   # per-motor plan
qgmax.trigger();  qgmax.read_status()
regime.write("micro")
best, samples = autofocus.run(motor_pv="32idbTXM:nf:m4",
                              image_pv="32idbSP1:Pva1:Image",
                              half_range_mm=0.5, steps=15)
```

Every helper returns `None` (reads) or `False` (writes) on failure —
no exceptions on transient EPICS problems. Read the return value.

Module map:

| module                        | purpose |
|-------------------------------|---------|
| `bl_gui.headless.layout`      | Parse the layout JSON; enumerate motors/panels/actions |
| `bl_gui.headless.motors`      | Bounded `subprocess` caget / caput / DMOV wait |
| `bl_gui.headless.calib`       | `interp_at_energy`, `move_motors_to_energy`, `_polyfit_interp` |
| `bl_gui.headless.qgmax`       | Trigger + status for pystream's QGMax bridge |
| `bl_gui.headless.autofocus`   | Sharpness-sweep autofocus (`run(...)`) |
| `bl_gui.headless.regime`      | `read()`, `write()`, `is_nano()`, `ensure_exists()` |

---

## D. When to prefer the CLI vs. the Python API

- **CLI (`bash: bl-cli …`)** — one-shot operations from an agent
  bash tool. Runs in a fresh subprocess, so a hung EPICS call
  can't wedge the agent.
- **Python API** — when you're looping over the layout data or
  chaining reads/writes without re-paying the argparse cost, and
  you're already inside pystream / another Python process.

Both share the same underlying implementation — output shapes match
byte-for-byte.

---

## E. What NOT to do

- **Don't launch the full GUI headlessly.** `bl_gui bl32id.json`
  needs a display — the whole point of `bl-cli` is that it doesn't.
- **Don't use `pvaccess.Channel.put()`.** No timeout, wedges the
  worker pool. Always go through `bl_gui.headless.motors.caput`
  (or `bash: caput …`). This is a hard convention in the codebase.
- **Don't edit `src/bl_gui/layouts/*.json` directly.** Those are
  the shipped templates. Layouts are per-user at
  `~/.bl_gui/<bl>.json`; the GUI's Ctrl+S writes there.
- **Don't touch files under `/home/beams/USERTXM/…`.** IOC-side
  patches live outside this repo and are read-only for the agent
  (see Section 8 in the appendix for the txmoptics patch story).

---

## F. Layout JSON — what `load_layout(name)` returns

```python
{
  "name":  "bl32id",
  "path":  "/path/to/actual/file.json",
  "tabs":  ["User Mode", "Expert Mode"],
  "panels": {
    "Zone Plate::User Mode": {
      "tab":         "User Mode",
      "title":       "Zone Plate",
      "geometry":    [x, y, w, h] | None,
      "motors":      [
        {"label": "ZP X", "pv": "32idbTXM:mcs2:c1:m13",
         "custom": False, "twv": ""}, ...
      ],
      "buttons":     [{"label", "type", "action", ...}, ...],
      "pv_fields":   {field_id: str_pv | dict},
      "custom_rows": [...],
    },
    ...
  },
  "deleted_panels": [...],
}
```

Panel keys are `"BaseTitle::TabName"` (or `"BaseTitle#N::TabName"`
for user-duplicated panels). `motors` is the same list saved to
`_mcs` in the raw JSON. `buttons` reflects saved CfgButton state —
often empty; defaults are constructed by the GUI at build time,
not persisted.

---

# Deep reference (implementation notes)

Everything below is for the engineer *refactoring* bl_gui — the
architecture, the widget hierarchy, the layer separations, the
gotcha list. Agents using bl_gui through the CLI or Python API
above don't need any of it.

---

## 1. Purpose

bl_gui is a generic PyQt5 + pvaccess motor / optics control panel,
originally built for the APS 32-ID-B transmission X-ray microscope
(`layouts/bl32id.json`) and generalised to support multiple beamlines
through per-beamline JSON layout files.

It is a **thin GUI on top of EPICS**: every interactive widget either
issues a `caput` (subprocess-bounded) or subscribes to a PV via
`pvaccess` and renders the live value. There is **no business logic in
the IOC layer**; computations like calibration interpolation are kept
in Python on the GUI side.

---

## 2. Repo layout

```
bl_gui/
├── pyproject.toml            ─ setuptools build, console script `bl_gui`
├── README.md
├── AGENTS.md                 ─ this file
├── run_bl_gui.sh             ─ wrapper that activates the pystream conda
│                                env and launches the GUI
└── src/bl_gui/
    ├── __init__.py
    ├── __main__.py           ─ python -m bl_gui entry
    ├── main_window.py        ─ Win class, panels, save/load, all wiring
    ├── motor.py              ─ MC motor card widget; SET button,
    │                            flash-on-move
    ├── motor_debug.py        ─ "Motor Details…" dialog (per-card popup)
    ├── pv.py                 ─ PVEngine (pvaccess monitors) + caput_bg
    │                            (subprocess caput thread pool)
    ├── pv_field.py           ─ PVField (sp/rb/btn/btn_pair/cmb/led),
    │                            ValveField (3-PV row, optional
    │                            highlight_buttons mode), ToggleField
    │                            (single state-aware button)
    ├── widgets.py            ─ Panel (draggable frame), CfgButton
    │                            (configurable shell/caput/url/script
    │                            launcher), WidgetEditor dialog, helpers
    ├── row_builder.py        ─ "Add PV Row…" dialog used in edit mode
    ├── theme.py              ─ Qt stylesheet + _LAY default-path holder
    ├── layout.json           ─ default layout (legacy)
    ├── layouts/
    │   ├── bl32id.json       ─ committed beamline default (template)
    │   └── bl2bm.json
    └── beamlines/
        └── bl32id/
            ├── __init__.py
            ├── xanes_calib.py   ─ ZP energy-calibration table dialog,
            │                      JSON persistence
            ├── qgmax_trigger.py ─ writes pystream's QGMax request file
            └── autofocus.py     ─ scintillator-screen autofocus sweep
```

---

## 3. How the app starts

`bl_gui [<layout-name>] [edit]`

1. `main()` resolves the layout argument (absolute → cwd-relative →
   bundled `src/bl_gui/layouts/<name>` → bundled `<name>`). The
   resolved path is stored in `theme._LAY`.
2. `QApplication` is created. App-wide font is **DejaVu Sans 9pt**.
   HiDPI scaling and HiDPI pixmaps are enabled before the QApplication
   exists.
3. A global `_PressFlash` event filter is installed on the QApplication.
   It paints a translucent yellow `QFrame` overlay on **any**
   `QAbstractButton` for ~200 ms when the user clicks/presses-with-
   keyboard. The flash is applied **before** any slow caput runs, so it
   stays visible during stalls — visual confirmation that the click
   registered.
4. `Win(allow_edit=…)` constructs the window:
   * builds tabs (`User Mode`, `Expert Mode`),
   * for each tab calls `_build_all_panels(tab_name)` which constructs
     all panels (Shutters, Beam, Presets, In/Out, Energy, Camera, Crop,
     Cells, BPM/EPID, Shaker, Launchers, Displays, …). Motor panels are
     not built in: each one comes from the layout's saved `_mcs` list,
   * `_load_layout()` reads the per-user override file, falling back to
     the bundled template,
   * (if `allow_edit`) enters edit mode after a 0 ms QTimer,
   * `QTimer.singleShot(300, _start_monitors)` schedules monitor setup.
5. `_start_monitors` collects the union of PVs from every motor card
   and every `monitored_pvs()` helper, **then runs `monitor_many` in a
   background `threading.Thread`**. Each `pvaccess.Channel(pv, CA)` +
   `startMonitor()` can block for seconds on CA discovery; without the
   thread the GUI freezes for the duration.
6. PV updates flow back via `PVEngine.updated` (Qt signal,
   thread-safe). `Win._on_pv` dispatches each update to motor cards
   (`MC.apply_one`) and to PVField/ValveField/ToggleField widgets that
   declare a matching PV via their `pv` / `status_pv` attribute.

---

## 4. Layout: storage and overwrite-safety

### Per-user override

Layouts are saved to **`~/.bl_gui/<bl_name>.json`**, never to the
bundled file in the repo. Load order:

```python
def _lay_path():
    u = _user_lay_path()        # ~/.bl_gui/<basename(_LAY)>.json
    return u if os.path.isfile(u) else _bundled_lay_path()
```

This means:

* Different accounts on the same NFS-mounted home tree are isolated.
* The bundled `src/bl_gui/layouts/bl32id.json` stays as a clean
  beamline starter, committed to git.
* First run on a fresh account loads the bundled template. The first
  save (Ctrl+S or edit-mode exit) creates the user file.

### Save triggers

Saves are **explicit** (this is intentional — auto-saves were
overwriting hand-edited layouts):

| trigger | path |
|---|---|
| `Ctrl+S` / `File → Save Layout` | `_explicit_save_layout` → `_save_layout` |
| Exit edit mode | `_toggle_edit(False)` → `_save_layout` |
| `closeEvent` while in edit mode | `_save_layout` (only if `_edit_mode=True`) |
| TWV step Enter, click, etc. | **does not** save |

`_save_layout` writes via `tmp + os.fsync + os.replace` to make the
write atomic and survive a crash mid-save.

### What is saved

```python
{
  "_font_scale": 100,
  "_tabs": ["User Mode", "Expert Mode"],
  "_tab_sizes": {"User Mode": [w, h], ...},
  "_tab_label_fs": 9,
  "_deleted_panels": [...],
  "_panels": {key: [x,y,w,h]},      # geometry per panel
  "_tab_map": {key: "User Mode"},   # which tab holds the panel
  "_titles": {key: "Energy"},       # panel title text overrides
  "_title_fonts": {key: 9},
  "_buttons": {key: [CfgButton.to_dict(), ...]},
  "_styles": {"<key>|||<btn-text>": {bg, fg, fs, w, h}},
  "_mcs": {key: [{label, pv, custom, twv}]},
  "_pv_fields": {key: {field_id: pv | get_pvs_dict()}},
  "_custom_rows": {key: [row_cfg, ...]},
  "_io_labels": {fid: text},
  "_shaker_sync": {"enabled": bool, "cycles": N},  # only when not the default
  "_tables": {key: {"cols": [fractions], "rows": [fractions],
                    "items": {item_id: [row, col, rowspan, colspan]}}}
                                                   # user-drawn tables only
}
```

Panel keys are `"<Base>::<Tab>"` (e.g. `Energy::User Mode`).
Duplicated panels become `"<Base>#<N>::<Tab>"` to keep keys unique.

### Cross-tab sync

Single-GUI changes propagate across tabs in three ways:

* PV value changes — flow naturally via the EPICS monitor.
* PV **reassignments** (right-click → Edit PV…) — `_pv_field_rebind`
  → `_propagate_field_change` copies state to every sibling field
  (same `field_id`, same panel base name, different tab).
* In/Out header label renames — every fid's label is held in
  `self._io_labels[fid]` as a list of QLabels (one per tab); a rename
  walks the list.

---

## 5. PV layer (`pv.py`)

### `PVEngine`

* Single instance owned by `Win`, used by `_on_pv`.
* Thread-safe `monitor(pv_name)`: idempotent, lazy-creates a
  `pvaccess.Channel` and `startMonitor`. `monitor_many(list)` is just
  a loop — but **must** run off the GUI thread (see point 5 of section
  3).
* `_on_change` extracts the value via `_extract` (handles enum dicts
  with `index/choices`, char waveforms decoded as utf-8, fallbacks),
  emits `updated(pv_name, val)` on a Qt signal.
* `stop_all` sets `_shutting_down=True` and disconnects the signal
  **before** tearing channels down. Prior versions segfaulted on
  close because pvaccess callbacks could fire into half-deleted Qt
  objects.

### `caput_bg(pv, val, t=5.0)`

* Submits to a 16-worker `ThreadPoolExecutor`.
* Uses bounded `subprocess.run(["caput", pv, str(val)], timeout=t)` —
  not `pvaccess.Channel.put()`, which has no timeout and was observed
  to wedge under heavy use, freezing the worker pool and stalling the
  GUI.
* Logs failures (`[CAPUT] PV=val rc=N stderr=…`); silent on success.

---

## 6. Widgets (`pv_field.py`)

### `PVField` — single-PV row

`kind`:

| kind | widget | direction |
|---|---|---|
| `sp` | QLineEdit | caput on Enter |
| `wf` | QLineEdit | long text: `caput -S` on Enter; PV must be a CHAR waveform (beats the 40-char `stringout` limit) |
| `rb` | QLabel    | monitored, displays formatted value (`fmt`) |
| `cmb` | QComboBox | monitored; caput selected enum index |
| `btn` | QPushButton | caput a fixed `button_value` on click |
| `btn_pair` | two QPushButtons | each caputs to a different PV/value |
| `led` | QLabel "●" | monitored; lights green when non-zero |

`sp` widgets carry a distinct dark-blue background (`#2c3e50`) with a
bright blue border so editable fields are obviously different from
read-only labels.

### `ValveField` — three-PV row

`status_pv` (monitored) + `on_pv` (action) + `off_pv` (action). Two
buttons. Has flags:

* `pulse=True` (default): on click writes `value`, then 300 ms later
  writes `0`. Required for edge-triggered PLC bits which latch high
  and would refuse subsequent writes.
* `invert_status=False`: for `CLSD_PL` shutter records where 1 means
  closed; flips the on/off interpretation.
* `vertical=False`: when `True`, lays out as `[name][status][btn][btn]`
  vertically — used for the Shutters panel.
* `highlight_buttons=False`: hides the status label; instead renders
  the active button bright/bold and the inactive one dimmed. Used for
  Camera Acquire and Shaker run/stop.
* `status_on_text`/`status_off_text`: customise the status-label text
  (default `"ON"`/`"OFF"`; shutters use `"OPEN"`/`"CLOSED"`).
* `on_value`/`off_value`: int **or** string. Strings get caput'd
  literally — used for the Uniblitz shutter where the PV is an enum
  with names `"Open"`/`"Close"`.

`update_value` strings list of recognised on-states:
`on, open, true, high, yes, 1, run, running, active, busy, start,
started, enable, enabled, acquire, acquiring`.

### `ToggleField` — single state-aware button

Same monitor/edit-trigger structure as ValveField but with one
button. `state_label=True` makes the button text reflect the **current
state** (e.g. `YES`/`NO`) instead of what the click will do
(`Enable`/`Disable`); the colour (green=on, red=off) follows state in
both modes.

### Right-click menus

Every PV-bound widget exposes `Copy <name>: <pv>` entries (always
available, regardless of edit mode). Edit-mode adds the `Edit…`,
`Delete Row`, `Add PV Row here…` entries.

---

## 7. CfgButton (configurable launcher)

`widgets.CfgButton` is a `QPushButton` with `action_type` ∈
{`shell`, `caput`, `url`, `script`} and an `action` string.

* In edit mode, right-click → `Edit…` opens a `WidgetEditor` dialog
  whose **third tab** is **Action** (label, action_type, action) —
  the PV tab is hidden for CfgButtons because they don't talk to a
  single PV.
* `to_dict()` saves `label, type, action, bg, fg, font_size`.
* The Energy panel's *Calibration*, *Cal Files*, the QGMax button,
  and the Launchers/Displays/Presets panels are all CfgButtons.

### Default-button merge

Launchers / Displays / Presets panels register two attributes on
themselves at build time:

* `p._cfg_btn_defaults = (bg, fg, font_size)` — colour scheme.
* `p._default_btn_specs = [(label, cmd) | (label, atype, cmd)]` —
  the canonical default set.

On load, `_load_layout` clears `p.custom_buttons`, then iterates the
**saved** button list. **If a default's label OR action is missing
from the saved list**, the default is appended (so newly added defaults
appear for users with old saves). Buttons saved with a stale
`bg="#2d2d2d"` are forcibly rewritten to the panel's current default
colours; user-customised colours are preserved.

For Launchers panel `_grid_cols=4`, Displays `_grid_cols=3` — the
load path uses these to restore the grid `(row, col)` placement.

---

## 8. Energy panel — calibration plumbing

The Energy panel's *Go* button is **not** a default `caput PV value`.
Its handler `_on_set_energy` does:

1. Validate the SP via `_on_energy_sp_return` (range 6.5–12 keV is
   enforced before `caput`).
2. Read the **`Use Calibration`** toggle (`32id:TXMOptics:EnergyUseCalibration`).
3. **If `YES`** → call `_move_motors_from_plugin`:
   * Read calibration table from
     `~/.bl_gui/bl32id_zp_calibration.json`.
   * For each axis (X/Y/Z/QG-V/QG-H), polynomial-fit the (E, value)
     pairs (`_polyfit_interp`, degree = `min(3, N-1)`), evaluate at
     the target energy, and synchronously `caput` the result to the
     motor PV. The synchronous caput surfaces failures in real time.
4. **If `NO`** → no motor moves; just step 5.
5. `caput_bg("32id:TXMOptics:EnergySet", 1)` — fires the IOC's
   energy-change handler for the mono and undulator.

The IOC's cal-file machinery (`txmoptics.py`) is **bypassed entirely**
in the YES path. Cal-file PVs are only touched by the explicit
**Generate Cal Files** button (purple) in the Energy panel:

* Reads target = current SP, range = `range_keV` from the calibration
  JSON, and the calibration table.
* Writes `Energy_<E−range>keV.txt` and `Energy_<E+range>keV.txt` into
  `/home/beams/USERTXM/epics/synApps/support/txmoptics/iocBoot/iocTXMOptics/`.
* Each file contains `energy <kev>\n<motor_pv> <value>\n…`.
* Synchronously `caput`s **just the filenames** to the
  `EnergyCalibrationFileOne/Two` PVs (those are 40-char `stringout`
  records — full paths get truncated). The IOC's working directory is
  expected to resolve them.

The **Range ± (keV)** spinbox in the Energy panel persists on every
change to `range_keV` in the same JSON.

### Calibration JSON format

```json
{
  "pvs": {
    "energy_rb_pv": "32ida:BraggERdbkAO",
    "energy_units": "keV",
    "zp_x_pv":      "32idbTXM:mcs2:c1:m13",
    "zp_y_pv":      "32idbTXM:mcs2:c1:m14",
    "zp_z_pv":      "32idbTXM:mcs2:c1:m15",
    "qg_v_pv":      "32idQG:m1",
    "qg_h_pv":      "32idQG:m2"
  },
  "points": [
    [E_eV, X_mm, Y_mm, Z_mm, QGV_mm, QGH_mm],
    ...
  ],
  "range_keV": 0.5
}
```

Legacy formats (4-column `[E, ZP, X, Z]`, 5-column `[E, ZP, X, Y, Z]`)
are auto-migrated on load: the ZP-focus column folds into the Z slot
when Z is empty.

`xanes_calib.py` exposes `load_config()` / `save_config(cfg)` used by
both the dialog and the energy handler.

The dialog auto-saves on **any** close (X, Alt+F4, `Save & Close`) so
edits aren't silently lost.

### IOC-side patch (`txmoptics.py`)

Lives outside this repo at
`/home/beams/USERTXM/epics/synApps/support/txmoptics/txmoptics/txmoptics.py`.
A patch was added to the calibration loop (around line 909) so any PV
in the cal file that doesn't match the named aliases (`DetectorZ`,
`ZonePlateZ/X/Y`) is `caput` directly via `epics.PV(pv).put(val,
wait=True)`. This is what makes Queensgate motors (or any other motor
the cal file mentions) move through the IOC path.

---

## 9. Beamline-specific code

`src/bl_gui/beamlines/<bl_name>/` holds beamline integrations. Each
sub-package is a normal namespace package; it is auto-discovered by
`setuptools.packages.find` (so an editable install picks new ones up
on `pip install -e .` only — re-run if you add a new sub-package).

* **xanes_calib.py** — the calibration table dialog (above).
* **qgmax_trigger.py** — `trigger()` writes
  `~/.pystream_qgmax_request.json` with a fresh timestamp; pystream's
  `QGMaxBackgroundWatcher` polls that file and runs one optimization
  cycle. `read_status()` reads
  `~/.pystream_qgmax_response.json` and returns
  `{running, started_ts, completed_ts, started_at}`.
  The main GUI's QGMax button polls this every 500 ms and styles
  itself running/idle.
* **autofocus.py** — sweeps a focus motor across `center ± half_range`,
  pulls a frame from a PVA image PV, computes variance-of-Laplacian
  sharpness, and drives the motor to the maximum. Importable as
  `autofocus.run(motor_pv=…, image_pv=…, …)` or runnable as
  `python -m bl_gui.beamlines.bl32id.autofocus`.

---

## 10. Editing in the GUI

Two ways to enter edit mode:

* CLI: `bl_gui <layout> edit` starts in edit mode.
* Runtime: click the **Edit** toggle in the top bar. No relaunch —
  edit mode is a runtime state, not a startup permission gate.

In edit mode:

* Nothing inside a panel is interactive: `edit_drag.EditModeGuard`
  (an application event filter) swallows left clicks, keys and wheel
  events aimed at panel contents, so no button, setpoint or combo can
  fire a caput / shell action. Right-click menus still work, and
  widgets flagged `_bl_gui_always_enabled` (web-view URL bar) stay live.
* Drag a motor card to reorder it within its panel or drop it into any
  other panel (an orange line marks the slot).
* Buttons are placed in a table you draw: right-click a panel → **Draw
  Table**. It starts from the panel's current look (nothing moves) and
  shows dashed lines. Drag a line to move it; drag it onto the table
  border or onto its neighbour to delete it (refused if two items would
  share a cell); right-click → **Add Column / Row Line Here** to draw a
  new one. Drag any button (CfgButton, plain button like QGMax, or a PV
  row containing buttons) into a cell: empty cell = move, occupied cell
  = swap. Drag the orange corner handle to span neighbouring empty
  cells. Lines are fractions of the panel, so the table scales when the
  panel is resized. **Remove Table** returns to a plain grid (the
  panel's own layout comes back on the next load). Panels without a
  table don't move their buttons. Implementation: `table_layout.py`
  (TableLayout), ids / form→grid conversion in `cell_layout.py`.
* Esc cancels a drag, every move is undoable, a short click selects,
  and pressing anywhere else on a panel moves the panel.
* Panels can be dragged and resized; geometry snaps to a 10 px grid
  and to sibling-panel edges (6 px tolerance). Hold **Shift** to
  bypass snapping for 1 px precision. Dashed orange lines appear
  while snapping to show which edges are aligning.
* Right-click a Panel: rename, change title font, add motor / PV row,
  duplicate, delete, copy/paste to clipboard, move to tab.
* Right-click an MC motor card: open Motor Details, edit motor PV,
  duplicate, change font, delete.
* Right-click a PVField/ValveField/ToggleField: edit PV(s), delete
  row, add PV row here.
* Right-click a CfgButton: edit Action (label, type, command).

### Docks

Two dockable widgets appear in edit mode. Users can drag them out or
close them; they reappear on next entry to edit mode.

* **Panels** (left) — tree of tabs → panels. Click a row to select
  that panel: it comes to the front and populates the inspector.
* **Properties** (right) — inline editor for the selected widget.
  * Panel selected: title, title font, x/y/w/h, tab, delete.
  * MC selected: label, PV, tweak value, custom-label flag, delete.
  * (PVField/CfgButton use their right-click dialogs for now.)

Every edit through the docks records an undo op.

### Keyboard

| Shortcut | Action |
|---|---|
| `Ctrl+S` | Save layout |
| `Ctrl+Shift+S` | Save layout as… |
| `Ctrl+Z` | Undo |
| `Ctrl+Shift+Z` / `Ctrl+Y` | Redo |
| `Ctrl+V` | Paste panel from clipboard |
| `Ctrl+=` / `Ctrl+-` / `Ctrl+0` | Motor-card font boost / shrink / reset |

### Undo / Redo

Bounded 200-entry op-based history. Wired ops:

* Move / resize a panel (drag or via inspector spinboxes).
* Rename a panel (right-click or inspector).
* Change a panel's title font.
* Delete a panel — snapshot captured beforehand so undo rebuilds it
  with every widget, PV wiring, button, and motor card intact.
* Add a panel via `+ Panel`, `+ Widget`, or `+ Widget → Presets ▸`.
* Move a panel to another tab.
* Paste a panel from the clipboard.
* MC label / PV / tweak / custom-label edits via the inspector.

Motor-card PV changes via right-click dialogs and PVField/CfgButton
edits are not yet undoable — they still work, just outside history.

### Clipboard

Right-click any panel → **Copy Panel to Clipboard** writes a
JSON snapshot to `~/.bl_gui/clipboard.json`. The clipboard is a
single slot and survives quit/relaunch. Paste (right-click any
panel → **Paste Panel from Clipboard**, or `Ctrl+V`, or Edit menu)
rebuilds the panel on the current tab via the preset/plugin
registry, offset by `(+30, +30)` from the source coords. Works
across layouts: copy from `bl32id`, quit, launch `MyGui`, paste.

### Panel duplication

Same mechanism as clipboard paste, in-process — the source's
geometry, title, layout orientation, motor cards, and custom
buttons are captured (via `CfgButton.to_dict` / MC serialization)
and reproduced in a new panel with a unique `#N` suffix.

### The font slider

The top-bar font slider (50–200 %) re-applies fonts to every motor
card. Independent per-category font scales (titles / labels /
values / buttons) live in the **Fonts…** dialog and affect every
non-MC widget across the GUI at once.

---

## 11. Conventions baked into this codebase

* **No comments unless the *why* is non-obvious.** The codebase
  follows a "narrate intent, not the code" rule — most one-liners
  carry no comment.
* **Defer expensive PV work off the GUI thread.** Monitor setup runs
  in a `threading.Thread`. caput goes through a 16-worker pool.
  Synchronous caput (used in the energy handler) uses
  `subprocess.run(["caput", …], timeout=…)` with a hard timeout.
* **Subprocess `caput`/`caget` over `pvaccess`.** The pvaccess Python
  bindings have no put-timeout and were observed to wedge; the
  EPICS-base `caput` CLI binary has a robust timeout model and is
  always used for writes.
* **Always quote PV string values into caput**: `subprocess.run(["caput",
  pv, str(val)], …)`. Argv form, not shell.
* **Per-user persistence.** Config files live under `~/.bl_gui/`.
  Bundled defaults stay clean.
* **Atomic writes.** Every `_save_layout` call does
  `open(tmp, "w") + fsync + os.replace`.
* **Permission boundary.** Anything that lives outside this repo —
  e.g. `/home/beams/USERTXM/epics/synApps/support/txmoptics/...` — is
  **read-only** for the agent. Patches have been provided as
  copy-pasteable snippets rather than direct edits.

---

## 12. Known gotchas

| symptom | cause | fix |
|---|---|---|
| `[Errno 2] No such file or directory: ''` from txmoptics | EnergyCalibrationFile* PV was empty when EnergySet ran (race) | Cal files are now sync-caput'd, and only by the explicit Generate Cal Files button |
| Cal file path truncated to 40 chars | EPICS `stringout` 40-char limit | Write filenames only, IOC resolves via its own CWD |
| Buttons don't flash visibly | `QGraphicsColorizeEffect` is suppressed by inline stylesheets | Use the QFrame overlay `_PressFlash` (current implementation) |
| Stale gray button colours after pip install | `CfgButton.from_dict` uses the saved `bg` ("#2d2d2d") | Load-path forcibly overrides "#2d2d2d" with `_cfg_btn_defaults` |
| Same calibration appears in two accounts | Layout JSON saved into the bundled (NFS-shared) path | Save path is now `~/.bl_gui/<bl_name>.json` |
| Motors don't follow `caput` | `.SET=1` (set mode), motor disabled, or limit reached — *not* a GUI bug | `caget pv.SET pv.DISP pv.HLS pv.LLS pv.LVIO` to diagnose |
| MEDM display fields are white | Macro substitutions missing (e.g. `dcm_motors9.adl` needs `P, P1, M1..M9`) | Pass full macro list in the `medm -macro` arg |
| Segfault on close | pvaccess callback firing into a half-torn-down Qt | `PVEngine.stop_all` sets `_shutting_down=True` and disconnects the signal first |
| Random GUI freezes | pvaccess `Channel.put()` blocking the worker pool | All caputs go through bounded `subprocess.run(["caput", …], timeout=t)` |

---

## 13. Running

```
# Editable install in the active conda env
pip install -e .

# Run with the bl32-ID bundled layout
bl_gui bl32id.json

# Edit mode
bl_gui bl32id.json edit

# Or via the wrapper which activates pystream conda env
./run_bl_gui.sh
./run_bl_gui.sh edit
```

Conda env requirement: `pystream` (as set up at APS); the package
declares `PyQt5 >= 5.15` and `pvapy` (which installs `pvaccess`).
`numpy` is required for the polynomial calibration interpolation.

---

## 14. Where to extend

* **New beamline** → add `src/bl_gui/layouts/<bl>.json` and
  optionally a sub-package `src/bl_gui/beamlines/<bl>/`. Run
  `bl_gui <bl>.json edit` to lay it out and save. New layouts should
  set `"_no_defaults": true` at top level so no TXM-flavoured
  defaults get built and destroyed on load.
* **Declarative panels** (no Python): a panel whose name has no preset
  is built from the layout alone — motor cards from `_mcs`, PV rows from
  `_custom_rows` (kinds `sp`, `wf`, `rb`, `cmb`, `led`, `btn`,
  `btn_pair`, `valve`, `toggle`; `opts` carries e.g. `fmt`, `choices`,
  `invert` for an LED lit at zero, and the ValveField / ToggleField
  options such as `invert_status`, `pulse`, `status_on_text`), buttons
  from `_buttons`. `"_panel_layout": {key: "form" | "vbox" | "hbox" |
  "grid"}` picks the panel's layout. `layouts/fact.json` (FACT, 19-BM,
  translated from `mct_main.adl`) is built this way end to end. Avoid
  panel names that match a preset (`Energy`, `Camera`, `Shutters`, …).
* **New PV-bound widget kind** → add to `pv_field.PVField._build_inner`,
  give it a stable id, register a `monitored_pvs()` and
  `update_value()` if it should react to a PV.
* **New droppable widget or preset** → register via `widget_registry`
  (see Section 14a below). No edits to `main_window.py` needed.
* **New programmatic action button** → add to
  `Win._build_all_panels` as a `CfgButton` with the right
  `action_type`/`action`, *and* register a default spec on the panel
  (`p._default_btn_specs`) so future installs auto-include it.
* **Integration with another pystream tool** → mimic
  `qgmax_trigger.py`: a tiny module that writes a request file plus a
  `read_status()` helper, with a button in the main window polling
  the status file.

---

## 14a. `widget_registry` — pluggable widgets

Every entry in the `+ Widget` menu goes through
`bl_gui.widget_registry`. Two flavours:

* **Atomic** — a factory that returns a `QWidget`. bl_gui drops it
  into a fresh `Panel` via `_add_widget_from_registry`. Motor cards,
  PV rows, valves, LEDs, action buttons, camera views, MCTOptics
  view are atomics.
* **Preset** — a builder that owns the whole panel (creates it via
  `win._make_panel` and populates it fully). Every `_build_panel_*`
  method on `Win` is registered as a preset (Shutters, Machine info,
  Energy, Camera, Launchers, ALL STOP, …). There are no motor-group
  presets: a motor panel is defined only by its saved `_mcs` motor list
  in the layout JSON, so no beamline's motors leak into another's.

### Registering a widget

Drop a module in `src/bl_gui/widgets_ext/` (in-repo) or
`~/.bl_gui/widgets/` (per-user). Both directories are auto-imported
at Win construction, so any `register_*` call at import time takes
effect. See `src/bl_gui/widgets_ext/example.py` for the reference.

```python
from bl_gui.widget_registry import register_widget, register_preset

# Atomic — call-style
def _mywidget(parent):
    return MyWidget(parent=parent)
register_widget("My Widget", "MyWidget", 300, 200, _mywidget)

# Atomic — decorator-style
@register_widget("My Widget", "MyWidget", 300, 200)
def _mywidget(parent):
    return MyWidget(parent=parent)

# Preset — builder takes (win, tab_name)
def _mypreset(win, tab_name):
    p, _ = win._make_panel("MyPreset", 400, 300, tab_name)
    # ... populate p ...
register_preset("My Preset", "MyPreset", 400, 300, _mypreset)
```

Parameters: `menu_label` (visible in `+ Widget`), `default_name`
(also used as the saved panel base name for layout name-match on
reload), `default_w`, `default_h`, factory/builder.

### How the load path finds presets

For any panel key in the JSON's `_panels` that isn't already
constructed (which is every panel when `_no_defaults: true`), the
loader:

1. Looks in `_plugin_widgets[key]` for an explicit atomic-widget
   kind — if present, calls `_add_widget_from_registry(kind, ...)`.
2. Otherwise matches the key's base name against
   `_widget_registry.preset_for_base(base)`. If a preset owns that
   name, its builder runs.
3. Otherwise creates an empty placeholder panel (survives motor
   cards from the saved `_mcs` block).

So a layout can be entirely declarative: list its panels in
`_panels`, and each panel's base name resolves to a registered
preset builder. No hidden Python defaults.

---

## 15. EPICS PVs and CLI tools

This codebase assumes a working EPICS environment (`EPICS_CA_ADDR_LIST`
or auto-discovery), with the standard CLI binaries on `$PATH`.

### CLI tools used

| binary | role | typical use here |
|---|---|---|
| `caget`  | one-shot read | bounded `subprocess.run(["caget", "-t", pv], timeout=…)` for reading cal-file PVs, `MaxSizeX/Y` for binning math, motor RBVs in autofocus |
| `caput`  | one-shot write | the **only** write path used by bl_gui (see `pv.caput_bg` and the sync caput in `_apply_zp_calib_from_plugin`) |
| `caput -S` / `caget -S` | string-coerce a char waveform | used for cal-file PV emptiness detection — char waveforms otherwise show "0 …" byte counts |
| `medm`  | open `.adl` displays | every entry in the **Displays** panel is `medm -x -macro '…' /path/file.adl &` |
| `pvaccess` (Python) | live PV monitors and PVA image fetch | `pv.PVEngine` for monitors, `autofocus._grab_image` for one-shot image grabs |

`pvaccess.Channel.put()` is **never** used. It has no timeout and was
observed to wedge the worker pool. Always go through `subprocess` +
the `caput` CLI for writes; pvaccess is monitor-only.

### PV record types we touch

| record | notes / gotchas |
|---|---|
| `motor`         | Writing to the bare PV name (`32idbTXM:mcs2:c1:m13`) targets `.VAL` and moves the motor. `.RBV` is the readback. Fields used: `RBV`, `VAL`, `DMOV`, `MOVN`, `EGU`, `DESC`, `HLS`, `LLS`, `LVIO`, `TWV`, `TWF`, `TWR`, `STOP`, `SET`. The `_able` companion record (e.g. `32idbTXM:mcs2:c1:m13_able`) follows APS convention: `0` = enable, `1` = disable. |
| `bi` / `bo`     | Enums with `ZNAM`/`ONAM` (e.g. `Yes`/`No`, `Run`/`Stop`, `Acquire`/`Done`, `Open`/`Close`). pvaccess delivers a dict `{"index": N, "choices": [...]}` — `_extract` returns `choices[idx]` so `update_value` sees the **string**. The on/off-state matcher in `ValveField` / `ToggleField` therefore lists every plausible string spelling. caput accepts either the integer index or the string name. |
| `mbbi` / `mbbo` | Same dict structure, more states. Same handling. |
| `stringout`     | **40-char limit** (silent truncation past 40). Use bare filenames, not full paths. Hit by `EnergyCalibrationFileOne/Two`. |
| `waveform` (CHAR) | Long-form strings. Read with `caget -S` to get the string; raw `caget` returns the byte-count + bytes form. Empty waveforms show `"0"` (zero bytes). |
| `ai` / `ao`     | Plain analog. Energy SP, exposure time, AcquireTime, etc. |
| `longout` / `longin` | Integer counters / set-points. Camera `BinX`, `SizeX`, `MaxSizeX_RBV`. |
| `calc` / `transform` | TXMOptics composite PVs (`Energy`, `EnergySet`, `EnergyBusy`). Writing `EnergySet=1` triggers the IOC's energy-change handler. |
| `proc`-on-put   | `Open.PROC` / `Close.PROC` etc. — any write fires the `process` of the linked record. `caput PV 1` is the standard way to "trigger" a sequence. The shutter pair `32idb:rshtrA:Open.PROC` / `Close.PROC` work like this. |

### PV naming conventions at bl32-ID

| prefix | scope |
|---|---|
| `32id:TXMOptics:…` | TXMOptics composite IOC (Energy, EnergySet, EnergyBusy, Use Calibration, Cal File One/Two, MoveAllIn/Out, MovePinholeIn/Out, …) |
| `32ida:…`         | DCM / mono-side IOC (`BraggERdbkAO`, motors `m1..m8`) |
| `32idb:…`         | B-station soft IOC, has motor `m5` for the 9th DCM channel; `rshtrA/B:Open.PROC` shutter triggers |
| `32idbSoft:…`     | beamline soft IOC (`PLC1:C1`, `PLC1:oC2x`, `PLC1:oC3x` — valve PVs) |
| `32idbTXM:mcs2:c1:m1..m15` | piezo controller — Zone Plate, Pinhole, Beamstop, Sample motors |
| `32idbTXM:mcs:c2:m1/m2`    | MCS controller 2 motors (no Bertrand lens exists — old panel key name only) |
| `32idbTXM:nf:m2/m4`        | Nano Focus motors |
| `32idbTXM:ens:c1:m1`       | Ensemble |
| `32idQG:m1/m2`             | Queensgate piezo (V, H) |
| `32idbTXM:uniblitz:control` | Uniblitz shutter (single PV, enum `Open`/`Close`) |
| `32idbSP1:cam1:…`          | AreaDetector camera 1 (Acquire, AcquireTime, BinX/Y, SizeX/Y, MaxSizeX/Y_RBV) |
| `32idbSP1:Pva1:Image`      | AreaDetector PVA plugin — live NTNDArray image stream |
| `32idbSP1:Proc1:…`         | AreaDetector Proc plugin (filter, flat-field) |
| `32idbShaker:shaker:…`     | shaker controller (`run`, `frequency`, `numPoints`, `A:ampMult`, …) |
| `PB:32ID:STA_*_CLSD_PL`    | front-end shutter "closed-please" status — invert (`1` = closed) |
| `S32ID:USID:…`             | upstream insertion device (undulator) |
| `S-DCCT:CurrentM`, `S:ActualMode` | storage-ring bunch info |

### Image acquisition (PVA)

`autofocus.py` reads NTNDArray images via `pvaccess.Channel(...).get()`,
then `pv_obj.toDict()`. The dict has:

* `dimension`: list of `{size, ...}` per axis (use `[1]['size']` for
  rows, `[0]['size']` for cols).
* `value`: a sub-dict whose key is the dtype tag —
  `ubyteValue` / `ushortValue` / `uintValue` / `byteValue` /
  `shortValue` / `intValue` / `floatValue` / `doubleValue`. Pick
  whichever exists, reshape to `(ny, nx)`.

This is the canonical AreaDetector PVA layout; if a beamline switches
to `mjpg` or some other plugin, `_grab_image` needs adjustment.

### How we test PV existence quickly

```bash
caget 32id:TXMOptics:Energy 32id:TXMOptics:EnergyBusy
caget -t 32idbTXM:mcs2:c1:m13.RBV
caget -d dbr_class 32id:TXMOptics:EnergyCalibrationFileOne   # type info
cainfo 32idQG:m1                                              # full record info
```

If a PV is missing the IOC is down or your `EPICS_CA_ADDR_LIST` is
wrong. The bl_gui itself will silently fail to monitor (it logs
`[PV] failed to monitor <pv>: <err>`), and any `[CAPUT] … rc=...` log
line carries the actual stderr from `caput`.

---

## 16. Glossary

* **MC** — motor card, the visual block per motor (label, RBV, go-to,
  arrows + step, STOP, SET, Enable). Defined in `motor.py`.
* **PV** — EPICS Process Variable. All I/O is by PV name string.
* **CA / pvaccess** — the EPICS protocol layers. We use `pvaccess`
  Python bindings for monitors only; writes are CLI `caput`.
* **TWV / TWF / TWR** — motor record fields: tweak value, tweak
  forward, tweak reverse.
* **CLSD_PL** — APS shutter status record convention; 1 means
  *closed*. ValveField's `invert_status=True` handles it.
