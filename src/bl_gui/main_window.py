"""Main application window (beamline optics GUI) and entry point."""
import json
import os
import re
import subprocess
import sys
from typing import Dict, List
from functools import partial

from PyQt5 import QtCore, QtGui, QtWidgets

from .motor import MC, _DEFAULT_TABS, _fs, _rb, _act, set_font_scale
from .pv import PVEngine, caput_bg
from .pv_field import PVField, ValveField, ToggleField
from . import theme as _theme_mod
from .theme import _IMG, _PANEL_SS, _PANEL_SS_EDIT, _SS
from . import widget_registry as _wreg
from .inspector import PropertyInspector
from .outliner import PanelOutliner
from . import table_layout as _tables
from .edit_drag import (EditModeGuard, mcs_in_order, mc_container,
                        layout_containing, slot_of, detach, insert_at)


# ── XANES element edges — Energy-panel quick-select ─────────────────────
# K and L3 absorption edges in the mono's 6.5-12 keV window, values in
# keV (Bearden & Burr / NIST). Keep sorted by energy so the combobox
# reads naturally. The Energy panel wires each entry to a "Move" button
# that sets the SP, triggers the standard energy move, then auto-runs
# QGMax when the mono settles.

XANES_EDGES = [
    ("Mn K",  6.539),
    ("Fe K",  7.112),
    ("Co K",  7.709),
    ("Ni K",  8.333),
    ("Cu K",  8.979),
    ("Zn K",  9.659),
    ("Ta L3", 9.881),
    ("W L3",  10.207),
    ("Ga K",  10.367),
    ("Re L3", 10.535),
    ("Os L3", 10.871),
    ("Ge K",  11.103),
    ("Ir L3", 11.215),
    ("Pt L3", 11.564),
    ("As K",  11.867),
    ("Au L3", 11.919),
]


# ── Category-based font scaling ─────────────────────────────────────────
# The top-bar Font: slider rescales motor cards only. The Fonts... dialog
# adds four independent scales (Titles / Labels / Values / Buttons) that
# walk every non-MC widget and rewrite stylesheet pt values in place.

FONT_CATEGORIES = ("titles", "labels", "values", "buttons")
_PT_TOKEN_RE = re.compile(r'(\d+)(\s*pt\b)')


def _rescale_stylesheet(ss: str, factor: float) -> str:
    """Multiply every 'Npt' occurrence in a Qt stylesheet by factor.
    Clamps the minimum to 6pt so a small scale never yields unreadable
    text; the regex only touches numeric literals immediately followed
    by 'pt', so unrelated tokens (border widths, radii) are untouched."""
    if not ss or factor == 1.0:
        return ss

    def _sub(m):
        n = int(m.group(1))
        return f"{max(6, int(round(n * factor)))}{m.group(2)}"
    return _PT_TOKEN_RE.sub(_sub, ss)


def _inside_mc(w: QtWidgets.QWidget) -> bool:
    """Motor cards handle their own scaling; the category walk skips
    them entirely to avoid double-scaling their internals."""
    p = w.parent()
    while p is not None:
        if isinstance(p, MC):
            return True
        p = p.parent()
    return False


def _widget_category(w: QtWidgets.QWidget):
    """Return the font-scale category slug for a widget, or None to skip.
    Uses widget type + stylesheet fingerprint (readback labels use
    monospace and a green colour, so treat them as 'values' along with
    QLineEdits and QComboBoxes)."""
    from .widgets import Panel
    if isinstance(w, QtWidgets.QPushButton):
        return "buttons"
    if isinstance(w, (QtWidgets.QLineEdit, QtWidgets.QComboBox)):
        return "values"
    if isinstance(w, QtWidgets.QLabel):
        parent = w.parent()
        if isinstance(parent, Panel) and getattr(parent, "_title", None) is w:
            return "titles"
        ss = w.styleSheet() or ""
        if "monospace" in ss or "#2ecc71" in ss:
            return "values"
        return "labels"
    return None


def _bundled_lay_path():
    """Path to the beamline default layout bundled with the package
    (and committed to git). Used as a read-only template."""
    return _theme_mod._LAY


# Set by File → Save Layout As… when the user picks an explicit file;
# every later save in this session goes there instead of ~/.bl_gui/.
_SAVE_PATH_OVERRIDE = None

# Top-level layout keys the saver doesn't generate but must not drop
# (e.g. "_no_defaults", "_panel_grid_cols" or keys a newer version adds).
# Keys deliberately retired from the format are listed here so they
# don't come back via passthrough.
_RETIRED_LAYOUT_KEYS = frozenset({"_deleted_panels", "_nano_mode"})


def _user_lay_path():
    """Per-user layout override path: ~/.bl_gui/<bl_name>.json.
    Every save writes here so one user's layout cannot overwrite another's,
    and the shared beamline template in the repo stays pristine."""
    if _SAVE_PATH_OVERRIDE:
        return _SAVE_PATH_OVERRIDE
    bl_name = os.path.splitext(os.path.basename(_theme_mod._LAY))[0]
    return os.path.expanduser(f"~/.bl_gui/{bl_name}.json")


# Kept as a module-level name for anything that used to import
# ``main_window._polyfit_interp``. The implementation now lives in
# ``bl_gui.headless.calib`` so the CLI, the agent, and this GUI share
# one copy of the polyfit + linear-fallback logic.
from .headless.calib import _polyfit_interp  # noqa: E402

_SHAKER_SYNC_DEFAULT = {"enabled": True, "cycles": 1}
# Ceiling for the auto-computed shaker frequency (manual entry is uncapped).
_SHAKER_AUTO_MAX_HZ = 10.0
# The camera's actual exposure. Auto follows it whoever changes it (this GUI,
# TomoScan's flat-field exposure, pystream, XANES …), not only typed values.
_CAM_EXPOSURE_RBV = "32idbSP1:cam1:AcquireTime_RBV"


def _shaker_auto_freq(exposure, cycles, max_hz=_SHAKER_AUTO_MAX_HZ):
    """cycles / exposure, capped at max_hz. Over the cap, drop to the most
    whole cycles per exposure that fit; if even one cycle is too fast,
    use max_hz itself. Returns (freq_hz, cycles_used or None)."""
    if not exposure or exposure <= 0:
        return max_hz, None
    freq = cycles / exposure
    if freq <= max_hz:
        return freq, cycles
    n = int(max_hz * exposure + 1e-9)
    return (n / exposure, n) if n >= 1 else (max_hz, None)


def _lay_path():
    """Layout path actually used by load/save: prefer the user override
    (if it exists) on load; save always goes there so the bundled copy
    is never touched by a user session."""
    u = _user_lay_path()
    return u if os.path.isfile(u) else _bundled_lay_path()
from .widgets import CfgButton, Panel, _ButtonEditFilter, _change_font_size, _duplicate_widget, _edit_widget


class _TabCanvas(QtWidgets.QWidget):
    """Tab canvas that paints alignment guides during a Panel drag.

    Each child Panel sets ``self._drag_guides`` (list of
    ``(orientation, coord)`` tuples in canvas coordinates) while its
    edges are snapping to a sibling. Panel.mouseMoveEvent then calls
    ``self.parent().update()``, which fires this paintEvent — we walk
    every child Panel and draw a thin dashed line at each guide's
    coord across the full width/height. On mouse release the panel
    clears its guide list and requests another repaint, so the lines
    vanish.
    """

    _GUIDE_COLOR = QtGui.QColor("#e67e22")  # orange, matches edit chrome
    # Free space kept right of / below the last panel in edit mode, so its
    # resize corner stays reachable and it can be dragged larger.
    EDIT_SLACK = 80

    def fit_to_panels(self):
        """Grow the canvas to cover every panel. Panels are placed at
        absolute positions; without this, anything past the visible area
        (e.g. once the edit-mode side docks open) was cut off with no way
        to scroll to it."""
        self._fit_pending = False
        w = h = 0
        editing = False
        for ch in self.children():
            if isinstance(ch, Panel) and not ch.isHidden():
                g = ch.geometry()
                w, h = max(w, g.right() + 1), max(h, g.bottom() + 1)
                editing = editing or ch._edit
        slack = self.EDIT_SLACK if editing else 2
        self.setMinimumSize(w + slack, h + slack)

    def schedule_fit(self):
        if not getattr(self, "_fit_pending", False):
            self._fit_pending = True
            QtCore.QTimer.singleShot(0, self.fit_to_panels)

    def paintEvent(self, event):
        super().paintEvent(event)
        guides_v: set[int] = set()
        guides_h: set[int] = set()
        for ch in self.findChildren(Panel):
            for orient, coord in getattr(ch, "_drag_guides", ()) or ():
                if orient == 'v':
                    guides_v.add(int(coord))
                elif orient == 'h':
                    guides_h.add(int(coord))
        if not guides_v and not guides_h:
            return
        p = QtGui.QPainter(self)
        pen = QtGui.QPen(self._GUIDE_COLOR)
        pen.setStyle(QtCore.Qt.DashLine)
        pen.setWidth(1)
        p.setPen(pen)
        w = self.width(); h = self.height()
        for x in guides_v:
            p.drawLine(x, 0, x, h)
        for y in guides_h:
            p.drawLine(0, y, w, y)
        p.end()


class Win(QtWidgets.QMainWindow):
    def __init__(self, allow_edit=False, blank=False):
        super().__init__()
        # Suppress every Panel.setVisible(True) that fires during
        # construction (loader, preset builders, plugin recreate,
        # etc.). Over X11/NoMachine an unblocked show() on a Panel
        # whose parent chain isn't fully realized yet creates a
        # top-level X window per panel, producing the "hundreds of
        # small dark panels flashing" cascade. showEvent flips the
        # flag off and calls _show_all_panels() so every panel comes
        # up in one pass with the full hierarchy realized.
        Panel.defer_show = True
        self._allow_edit = allow_edit
        # Beamline name = currently loaded layout file's basename (no .json).
        # This gets updated by main() if the user passes a layout file.
        self._bl_name = os.path.splitext(os.path.basename(_lay_path()))[0]
        self.setWindowTitle(self._bl_name)
        self.resize(1800, 1000)
        # All motor cards and shutter/readback labels across ALL tabs
        self.mcs: List[MC] = []
        # PVField / ValveField rows: panel_key -> {field_id: widget}
        self._pv_fields: Dict[str, Dict[str, "PVField"]] = {}
        # User-added rows (via "Add PV Row..." in edit mode) — per-panel config
        # lists. Each entry = {kind, label, field_id, pv, on_pv, off_pv, opts}
        self._custom_rows: Dict[str, List[dict]] = {}
        # Built-in rows the user deleted: panel base name -> [field_id].
        self._deleted_fields: Dict[str, List[str]] = {}
        # Panels whose motor list must be saved even when empty (a card
        # was moved out / deleted), so presets don't rebuild defaults.
        self._mc_touched: set = set()
        self._pixel_inputs: dict = {}     # live inputs of the auto pixel size
        self._edit_guard = EditModeGuard(self)
        # Shaker frequency follows the GUI exposure: freq = cycles / exposure.
        self._shaker_sync = dict(_SHAKER_SYNC_DEFAULT)
        self._shaker_sync_widgets: list = []   # (checkbox, spinbox) per Shaker panel
        # panel_key -> Panel  (keys are "PanelName::TabName")
        self._panels: Dict[str, Panel] = {}
        self._tab_canvases: Dict[str, QtWidgets.QWidget] = {}
        self._panel_tab_map: Dict[str, str] = {}  # panel_key -> tab_name
        self._edit_mode = False
        self._next_panel_id = 0  # for generating unique keys
        self._tab_label_font_size = 8  # default tab label font pt
        self._deleted_panels: List[str] = []  # "BaseName::TabName" keys deleted by user
        # Op-based undo/redo — each entry is
        # {desc: str, undo: callable, redo: callable}. Every edit that
        # a user might reasonably want to reverse records an op here
        # before/after the mutation. Full-snapshot undo would be
        # simpler but requires hot-reload machinery we don't have.
        self._undo_stack: List[dict] = []
        self._redo_stack: List[dict] = []
        self._undo_in_progress = False  # suppresses recording during undo/redo replay
        # Currently-selected panel key for the property inspector.
        self._selected_panel_key: str | None = None
        # Per-tab window sizes: tab_name -> (width, height)
        self._tab_sizes: Dict[str, tuple] = {
            "User Mode": (1000, 600),
            "Expert Mode": (1800, 1000),
        }
        # Nano vs Micro regime. Nano = ZP in beam → interpolate ZP with
        # energy. Micro = ZP parked out → skip ZP X/Y (QG still moves).
        # Source of truth is ~/.bl_gui/regime.txt so any tool can update
        # it; bl_gui re-reads at every energy decision so an out-of-band
        # change is picked up without restarting.
        from .beamlines.bl32id import regime as _regime
        self._regime = _regime
        # Create the file with "nano" as the default if it doesn't
        # exist yet, so the file is always present on disk and the
        # user can edit it directly to change the regime.
        _regime.ensure_exists("nano")
        self._nano_mode = _regime.is_nano()
        print(f"[REGIME] startup -> {'NANO' if self._nano_mode else 'MICRO'} "
              f"(from {_regime.STATE_FILE})")

        # Per-category font scales (1.0 = 100%). The Fonts... dialog
        # and the load path both flow through _apply_font_scale, which
        # rewrites stylesheet pt values using a running factor from
        # the previous scale — so successive changes compound
        # correctly and per-panel title-font tweaks made in edit mode
        # aren't clobbered on reapply.
        self._font_scales = {c: 1.0 for c in FONT_CATEGORIES}


        cw = QtWidgets.QWidget(); self.setCentralWidget(cw)
        root = QtWidgets.QVBoxLayout(cw); root.setContentsMargins(4, 4, 4, 4); root.setSpacing(4)

        # ═══ TOP BAR ═══
        top = QtWidgets.QHBoxLayout(); top.setSpacing(6)
        self._title_lbl = QtWidgets.QLabel(self._bl_name)
        self._title_lbl.setStyleSheet("font-weight:bold;font-size:14pt;color:#73dfff;")
        top.addWidget(self._title_lbl)
        top.addStretch()
        # Edit controls — only created if launched with 'edit' argument
        self._font_label_widget = QtWidgets.QLabel("Font:")
        top.addWidget(self._font_label_widget)
        self.font_slider = QtWidgets.QSlider(QtCore.Qt.Horizontal)
        self.font_slider.setRange(50, 200); self.font_slider.setValue(100); self.font_slider.setFixedWidth(100)
        self.font_slider.setStyleSheet(
            "QSlider::groove:horizontal{border:1px solid #404040;height:6px;background:#2d2d2d;border-radius:3px;}"
            "QSlider::handle:horizontal{background:#2980b9;border:1px solid #3a95d8;width:14px;margin:-5px 0;border-radius:7px;}"
            "QSlider::handle:horizontal:hover{background:#3a95d8;}")
        self.font_slider.valueChanged.connect(self._change_font_scale); top.addWidget(self.font_slider)
        self.font_lbl = QtWidgets.QLabel("100%"); self.font_lbl.setFixedWidth(36); self.font_lbl.setStyleSheet("font-size:8pt;"); top.addWidget(self.font_lbl)
        # Per-category font scales (labels / values / buttons / titles) —
        # affects every non-MC widget across the GUI at once. Motor
        # cards keep using the slider above so power users don't lose
        # the fast one-knob adjustment.
        self.fonts_btn = QtWidgets.QPushButton("Fonts…")
        self.fonts_btn.setFixedSize(60, 28)
        self.fonts_btn.setStyleSheet(
            "background:#2d2d2d;color:#e0e0e0;font-size:9pt;"
            "border:1px solid #404040;border-radius:3px;")
        self.fonts_btn.clicked.connect(self._open_fonts_dialog)
        top.addWidget(self.fonts_btn)
        top.addSpacing(6)

        # Edit ↔ View toggle — always visible so a user in view mode can
        # switch to editing without relaunching. Checked = edit mode.
        # Clicking always allows edit (sets self._allow_edit=True), so
        # the mode is a runtime state, not a startup permission gate.
        self.edit_toggle_btn = QtWidgets.QPushButton("Edit")
        self.edit_toggle_btn.setCheckable(True)
        self.edit_toggle_btn.setFixedSize(70, 28)
        self.edit_toggle_btn.setStyleSheet(
            "QPushButton{background:#2d2d2d;color:#e0e0e0;font-size:9pt;"
            "border:1px solid #404040;border-radius:3px;}"
            "QPushButton:checked{background:#f39c12;color:#000;"
            "font-weight:bold;border:1px solid #e67e22;}")
        self.edit_toggle_btn.setToolTip(
            "Toggle between edit and view mode without relaunching. "
            "Edit mode: drag/resize panels, right-click to configure. "
            "View mode: normal beamline operation.")
        self.edit_toggle_btn.toggled.connect(self._on_edit_toggle_clicked)
        top.addWidget(self.edit_toggle_btn)
        top.addSpacing(6)

        self.add_panel_btn = QtWidgets.QPushButton("+ Panel"); self.add_panel_btn.setFixedSize(70, 28)
        self.add_panel_btn.setStyleSheet("background:#2d2d2d;color:#e0e0e0;font-size:9pt;border:1px solid #404040;border-radius:3px;")
        self.add_panel_btn.clicked.connect(self._add_new_panel)
        top.addWidget(self.add_panel_btn)

        # + Widget: dropdown of pre-built widget types. Two flavours:
        #   * atomic — factory returns a QWidget that we drop into a
        #     fresh Panel via _add_widget_from_registry.
        #   * preset — builder owns the whole Panel (Shutters, Beam
        #     Info, Energy, …). Registered by pointing at Win's
        #     _build_panel_* methods via PANEL_PRESETS.
        # Registrations come from three places, all unified through
        # bl_gui.widget_registry: (1) the built-in atomics defined in
        # _widget_registry() below, (2) any module under
        # bl_gui.widgets_ext (auto-imported), and (3) any .py the user
        # drops in ~/.bl_gui/widgets/. New widgets never require
        # editing this file.
        self._populate_widget_registry()
        self.add_widget_btn = QtWidgets.QPushButton("+ Widget"); self.add_widget_btn.setFixedSize(80, 28)
        self.add_widget_btn.setStyleSheet("background:#2d2d2d;color:#e0e0e0;font-size:9pt;border:1px solid #404040;border-radius:3px;")
        _wmenu = QtWidgets.QMenu(self.add_widget_btn)
        _wmenu.setStyleSheet("QMenu{background:#2d2d2d;color:#e0e0e0;} "
                             "QMenu::item:selected{background:#1e5a8e;}")
        # Atomic entries (Motor card, PV rows, Camera, MCTOptics, plus
        # anything registered from a widgets_ext module).
        for label, (default_name, default_w, default_h, _factory) in \
                self._widget_registry().items():
            _wmenu.addAction(
                label,
                lambda checked=False, k=label: self._add_widget_from_registry(k))
        # Preset entries as a submenu so the top-level menu doesn't
        # explode once every default panel is a droppable preset.
        presets = _wreg.registered_presets()
        if presets:
            _wmenu.addSeparator()
            _pmenu = _wmenu.addMenu("Presets ▸")
            _pmenu.setStyleSheet("QMenu{background:#2d2d2d;color:#e0e0e0;} "
                                 "QMenu::item:selected{background:#1e5a8e;}")
            for label in presets:
                _pmenu.addAction(
                    label,
                    lambda checked=False, k=label: self._add_preset_from_registry(k))
        self.add_widget_btn.setMenu(_wmenu)
        top.addWidget(self.add_widget_btn)

        # Snapshots browser — always visible (not gated on edit mode).
        # Autosaver runs regardless; this just opens the browser to
        # inspect / restore past states.
        self.snap_btn = QtWidgets.QPushButton("Snapshots")
        self.snap_btn.setFixedSize(90, 28)
        self.snap_btn.setStyleSheet(
            "background:#2d2d2d;color:#e0e0e0;font-size:9pt;"
            "border:1px solid #404040;border-radius:3px;")
        self.snap_btn.setToolTip("Browse hourly state snapshots and restore "
                                 "a past state PV-by-PV.")
        self.snap_btn.clicked.connect(self._open_snapshot_window)
        top.addWidget(self.snap_btn)

        self.add_tab_btn = QtWidgets.QPushButton("+ Tab"); self.add_tab_btn.setFixedSize(60, 28)
        self.add_tab_btn.setStyleSheet("background:#2d2d2d;color:#e0e0e0;font-size:9pt;border:1px solid #404040;border-radius:3px;")
        self.add_tab_btn.clicked.connect(self._add_new_tab)
        top.addWidget(self.add_tab_btn)

        # + New Layout — create a fresh blank layout file in ~/.bl_gui/
        # without needing the CLI. Doesn't switch this session's
        # layout; that still requires relaunching. See
        # _open_new_layout_dialog for the details.
        self.new_layout_btn = QtWidgets.QPushButton("+ New Layout")
        self.new_layout_btn.setFixedSize(100, 28)
        self.new_layout_btn.setStyleSheet(
            "background:#2d2d2d;color:#e0e0e0;font-size:9pt;"
            "border:1px solid #404040;border-radius:3px;")
        self.new_layout_btn.setToolTip(
            "Create a new empty layout in ~/.bl_gui/ (uses "
            "_no_defaults so the canvas starts truly blank). "
            "Relaunch bl_gui with its name to switch to it.")
        self.new_layout_btn.clicked.connect(self._open_new_layout_dialog)
        top.addWidget(self.new_layout_btn)

        # Hide edit-only controls unless launched in edit mode.
        # The Edit toggle button itself stays visible so a view-mode
        # session can enter edit mode via the top bar without needing
        # to relaunch.
        if not self._allow_edit:
            self._font_label_widget.setVisible(False)
            self.font_slider.setVisible(False)
            self.font_lbl.setVisible(False)
            self.add_panel_btn.setVisible(False)
            self.add_tab_btn.setVisible(False)
            self.add_widget_btn.setVisible(False)
            self.new_layout_btn.setVisible(False)
        # Sync the toggle button's initial checked state with the
        # runtime mode. Signals blocked so this doesn't re-fire
        # _on_edit_toggle_clicked before the widget tree is fully
        # constructed.
        self.edit_toggle_btn.blockSignals(True)
        self.edit_toggle_btn.setChecked(bool(self._allow_edit))
        self.edit_toggle_btn.blockSignals(False)

        root.addLayout(top)

        # ═══ TAB WIDGET ═══
        self.tab_widget = QtWidgets.QTabWidget()
        self.tab_widget.tabBar().setContextMenuPolicy(QtCore.Qt.CustomContextMenu)
        self.tab_widget.tabBar().customContextMenuRequested.connect(self._tab_context_menu)
        self.tab_widget.currentChanged.connect(self._on_tab_changed)
        root.addWidget(self.tab_widget)

        # ═══ PANEL OUTLINER (dock, left side) ═══
        # Tree of tabs → panels for quick navigation on crowded layouts.
        # Hidden BEFORE addDockWidget so it can never briefly appear
        # as a floating top-level window in view mode.
        self._outliner = PanelOutliner(self)
        if not self._allow_edit:
            self._outliner.setVisible(False)
        self.addDockWidget(QtCore.Qt.LeftDockWidgetArea, self._outliner)

        # ═══ PROPERTY INSPECTOR (dock, right side) ═══
        # Same hide-before-add pattern as the outliner.
        self._inspector = PropertyInspector(self)
        self._inspector.show_panel(None)
        if not self._allow_edit:
            self._inspector.setVisible(False)
        self.addDockWidget(QtCore.Qt.RightDockWidgetArea, self._inspector)
        self._inspector.visibilityChanged.connect(
            lambda *_: self._sync_view_menu())
        self._outliner.visibilityChanged.connect(
            lambda *_: self._sync_view_menu())

        # Create tabs. Skip _build_all_panels when:
        #   1) blank=True — CLI opened a name that doesn't exist yet.
        #   2) The layout JSON has "_no_defaults": true — explicit opt-out.
        #   3) The layout JSON has a non-empty "_panels" block — implicit
        #      opt-out. Any saved layout is authoritative; we rebuild
        #      each declared panel through the preset registry instead
        #      of the "build all defaults then delete most" path. The
        #      user can force the old behaviour by setting
        #      "_no_defaults": false in their JSON.
        # Fresh installs with no JSON at all still get the default
        # panel set so first-run isn't an empty window.
        _saved_panels = self._peek_layout_flag("_panels", None)
        _no_defaults_flag = self._peek_layout_flag("_no_defaults", None)
        if _no_defaults_flag is None:
            # Not set explicitly → infer from whether the layout has
            # panels defined (implicit opt-in).
            no_defaults = _saved_panels is not None
        else:
            no_defaults = bool(_no_defaults_flag)
        skip_build = bool(blank) or bool(no_defaults)
        for tab_name in _DEFAULT_TABS:
            self._create_tab(tab_name)
            if not skip_build:
                self._build_all_panels(tab_name)
        self._blank_layout = skip_build
        self._layout_no_defaults = bool(no_defaults)

        self._current_tab = ""
        self._load_layout()
        self.setStyleSheet(_SS)
        self._apply_tab_label_style()  # must be after setStyleSheet to not get overridden
        # Apply first tab's size and visibility
        if self.tab_widget.count() > 0:
            first = self.tab_widget.tabText(0)
            self._current_tab = first
            size = self._tab_sizes.get(first)
            if size:
                self.resize(size[0], size[1])
            self._on_tab_changed(self.tab_widget.currentIndex())
        # If launched with `bl_gui edit`, enter edit mode immediately.
        if self._allow_edit:
            QtCore.QTimer.singleShot(0, lambda: self._toggle_edit(True))
        QtCore.QTimer.singleShot(300, self._start_monitors)

        # Explicit save: Ctrl+S / menu. The GUI no longer auto-saves the
        # layout on close — this is the only way a save happens outside of
        # exiting edit mode, preventing accidental overwrites.
        menubar = self.menuBar()
        file_menu = menubar.addMenu("File")
        save_action = file_menu.addAction("Save Layout")
        save_action.setShortcut(QtGui.QKeySequence("Ctrl+S"))
        save_action.triggered.connect(self._explicit_save_layout)
        save_as_action = file_menu.addAction("Save Layout As…")
        save_as_action.setShortcut(QtGui.QKeySequence("Ctrl+Shift+S"))
        save_as_action.triggered.connect(self._save_layout_as)

        edit_menu = menubar.addMenu("Edit")
        undo_action = edit_menu.addAction("Undo")
        undo_action.setShortcut(QtGui.QKeySequence.Undo)
        undo_action.triggered.connect(self._undo)
        redo_action = edit_menu.addAction("Redo")
        redo_action.setShortcut(QtGui.QKeySequence.Redo)
        redo_action.triggered.connect(self._redo)
        edit_menu.addSeparator()
        paste_action = edit_menu.addAction("Paste Panel from Clipboard")
        paste_action.setShortcut(QtGui.QKeySequence("Ctrl+V"))
        paste_action.triggered.connect(self._paste_panel_from_clipboard)

        # View menu — toggle/reopen the editor side-docks, which the user
        # may have hidden via the dock's ✕ button to reclaim screen space
        # while resizing the main window.
        view_menu = menubar.addMenu("View")
        self._act_show_outliner = view_menu.addAction("Panels Outliner")
        self._act_show_outliner.setCheckable(True)
        self._act_show_outliner.triggered.connect(
            lambda on: self._toggle_dock_visible("outliner", on))
        self._act_show_inspector = view_menu.addAction("Properties Panel")
        self._act_show_inspector.setCheckable(True)
        self._act_show_inspector.triggered.connect(
            lambda on: self._toggle_dock_visible("inspector", on))
        view_menu.addSeparator()
        act_collapse_inspector = view_menu.addAction("Collapse Properties")
        act_collapse_inspector.setShortcut(QtGui.QKeySequence("Ctrl+Shift+P"))
        act_collapse_inspector.triggered.connect(
            lambda: self._inspector.toggle_collapsed()
                    if getattr(self, "_inspector", None) else None)
        act_collapse_outliner = view_menu.addAction("Collapse Outliner")
        act_collapse_outliner.setShortcut(QtGui.QKeySequence("Ctrl+Shift+O"))
        act_collapse_outliner.triggered.connect(
            lambda: self._outliner.toggle_collapsed()
                    if getattr(self, "_outliner", None) else None)

        # Keyboard zoom: Ctrl+=, Ctrl+-, Ctrl+0 to boost/shrink/reset font
        # scale without needing to see the top-bar slider.
        for keys, delta in (("Ctrl+=", +10), ("Ctrl++", +10), ("Ctrl+-", -10)):
            sc = QtWidgets.QShortcut(QtGui.QKeySequence(keys), self)
            sc.activated.connect(lambda d=delta: self.font_slider.setValue(
                max(50, min(200, self.font_slider.value() + d))))
        sc0 = QtWidgets.QShortcut(QtGui.QKeySequence("Ctrl+0"), self)
        sc0.activated.connect(lambda: self.font_slider.setValue(100))

        # Now that the View menu exists, mirror the docks' initial state
        # onto the checkable actions so the menu is correct from launch.
        self._sync_view_menu()

    # ── helpers ───────────────────────────────────────────────────────

    def _unique_key(self, base, tab_name):
        """Generate unique panel key: base::tab_name, with dedup."""
        key = f"{base}::{tab_name}"
        if key not in self._panels:
            return key
        self._next_panel_id += 1
        return f"{base}#{self._next_panel_id}::{tab_name}"

    def _register_pv_fields(self, panel, field_defs, form_layout):
        """Build PVField rows, wire into form_layout, and register them with the window
        so save/load + PV monitoring work.

        field_defs: list of (kind, row_label, field_id, default_pv, options_dict)
        """
        panel_key = panel.key
        slot = self._pv_fields.setdefault(panel_key, {})
        for kind, row_label, field_id, default_pv, opts in field_defs:
            f = PVField(kind=kind, pv=default_pv, field_id=field_id, parent=panel, **opts)
            form_layout.addRow(row_label, f)
            slot[field_id] = f

    def add_pv_row_dialog(self, panel):
        """Triggered by a panel's context menu — opens the row-builder dialog
        and, on accept, adds a live PVField/ValveField row to the panel."""
        from .row_builder import AddPVRowDialog
        existing = set(self._pv_fields.get(panel.key, {}).keys())
        # A new row must not reuse a deleted built-in id, or the next load
        # would delete the new row too.
        existing |= set(self._deleted_fields.get(panel.key.split("::")[0], []))
        dlg = AddPVRowDialog(existing_field_ids=existing, parent=panel)
        if dlg.exec_() != QtWidgets.QDialog.Accepted or not dlg.cfg:
            return
        self._add_custom_pv_row(panel, dlg.cfg, record=True)

    def _add_custom_pv_row(self, panel, cfg, record=True):
        """Instantiate a PVField / ValveField from a config dict and insert it
        into the panel. If record=True the config is also stashed in
        self._custom_rows so it persists across save/load."""
        kind = cfg.get("kind")
        field_id = cfg.get("field_id") or kind
        label = cfg.get("label", "")
        pv = cfg.get("pv", "")
        on_pv = cfg.get("on_pv", "")
        off_pv = cfg.get("off_pv", "")
        saved_opts = dict(cfg.get("opts", {}) or {})
        opts = dict(saved_opts)

        # Build the widget. Valve / toggle rows take the same options their
        # classes do (status inversion, texts, values, pulse, ...) from
        # "opts"; unknown keys are ignored.
        def _pick(allowed):
            return {k: v for k, v in opts.items() if k in allowed}
        if kind == "valve":
            # In a form / grid the row label already names the valve.
            in_columns = isinstance(panel.layout(), (QtWidgets.QFormLayout,
                                                     QtWidgets.QGridLayout))
            f = ValveField(status_pv=pv, on_pv=on_pv, off_pv=off_pv,
                           field_id=field_id, label_text=label, parent=panel,
                           show_name=not (in_columns and not opts.get("vertical")),
                           **_pick(("on_text", "off_text", "status_on_text",
                                    "status_off_text", "on_value", "off_value",
                                    "pulse", "btn_width", "invert_status",
                                    "vertical", "highlight_buttons")))
        elif kind == "toggle":
            f = ToggleField(status_pv=pv, open_pv=on_pv, close_pv=off_pv,
                            field_id=field_id, label_text=label, parent=panel,
                            **_pick(("open_text", "close_text", "open_value",
                                     "close_value", "pulse", "invert_status",
                                     "state_label")))
        elif kind == "btn_pair":
            f = PVField("btn_pair", "", field_id,
                        on_pv=on_pv, off_pv=off_pv,
                        button_text=opts.pop("button_text", "In/Out"),
                        parent=panel, **opts)
        else:
            f = PVField(kind, pv, field_id, parent=panel, **opts)

        # Insert into the panel's existing layout, adapting to its type
        lay = panel.layout()
        if lay is None:
            lay = QtWidgets.QFormLayout(panel)
            lay.setContentsMargins(6, 22, 6, 6); lay.setSpacing(4)

        if isinstance(lay, QtWidgets.QFormLayout):
            lay.addRow(label, f)
        elif isinstance(lay, _tables.TableLayout):
            # Drawn table: label + field go side by side in the first free
            # cell (a new bottom row if the table is full).
            wrap = QtWidgets.QWidget()
            hl = QtWidgets.QHBoxLayout(wrap); hl.setContentsMargins(0, 0, 0, 0); hl.setSpacing(4)
            if label:
                hl.addWidget(QtWidgets.QLabel(label))
            hl.addWidget(f, 1)
            lay.addWidget(wrap)
            panel.table_changed()
        elif isinstance(lay, QtWidgets.QGridLayout):
            row = lay.rowCount()
            lay.addWidget(QtWidgets.QLabel(label), row, 0)
            lay.addWidget(f, row, 1)
        else:
            # QVBoxLayout / QHBoxLayout — wrap label+field in a horizontal row
            wrap = QtWidgets.QWidget()
            hl = QtWidgets.QHBoxLayout(wrap); hl.setContentsMargins(0, 0, 0, 0); hl.setSpacing(4)
            if label:
                hl.addWidget(QtWidgets.QLabel(label))
            hl.addWidget(f, 1)
            # Insert before any trailing stretch so new rows stack at the top
            insert_at = lay.count()
            for i in range(lay.count() - 1, -1, -1):
                item = lay.itemAt(i)
                if item and item.spacerItem() is not None:
                    insert_at = i; break
            lay.insertWidget(insert_at, wrap)

        # Register the row so PV updates find it
        slot = self._pv_fields.setdefault(panel.key, {})
        slot[field_id] = f
        f.set_edit_mode(self._edit_mode)
        if hasattr(self, "_pve"):
            pvs = f.monitored_pvs()
            if pvs:
                self._pve.monitor_async(pvs)

        # Record for persistence
        if record:
            self._custom_rows.setdefault(panel.key, []).append({
                "kind": kind,
                "label": label,
                "field_id": field_id,
                "pv": pv,
                "on_pv": on_pv,
                "off_pv": off_pv,
                "opts": saved_opts,
            })

    def _delete_custom_row(self, field):
        """Delete a PV row from its panel and from the same panel on every
        other tab. Built-in rows (created by a panel preset, not via Add PV
        Row) are also recorded in _deleted_fields so the preset doesn't
        rebuild them on the next load."""
        field_id = getattr(field, "field_id", None)
        panel_key = next((k for k, slot in self._pv_fields.items()
                          if slot.get(field_id) is field), None)
        if panel_key is None:
            field.hide(); field.deleteLater()
            return
        base = panel_key.split("::")[0]
        siblings = [(k, slot[field_id]) for k, slot in self._pv_fields.items()
                    if k.split("::")[0] == base and slot.get(field_id) is not None]
        built_in = False
        for k, f in siblings:
            if not any(r.get("field_id") == field_id
                       for r in self._custom_rows.get(k, [])):
                built_in = True
            self._remove_field_row(k, f)
        if built_in:
            deleted = self._deleted_fields.setdefault(base, [])
            if field_id not in deleted:
                deleted.append(field_id)

    def _remove_field_row(self, panel_key, field):
        """Remove one PV row (field + its label) from one panel and from
        the registries."""
        field_id = getattr(field, "field_id", None)
        self._pv_fields.get(panel_key, {}).pop(field_id, None)
        rows = self._custom_rows.get(panel_key, [])
        self._custom_rows[panel_key] = [r for r in rows if r.get("field_id") != field_id]
        if not self._custom_rows[panel_key]:
            self._custom_rows.pop(panel_key, None)
        # Detach the whole row: label + the field widget. Every widget is
        # hidden + deleteLater'd, never deleted synchronously: this runs from
        # the field's own context menu, and that menu is a child of the
        # field, so QFormLayout.removeRow() (which deletes immediately)
        # destroyed the menu mid-exec_ and aborted the app.
        p = self._panels.get(panel_key)
        lay = p.layout() if p else None
        doomed = []
        if isinstance(lay, QtWidgets.QFormLayout):
            taken = lay.takeRow(field)
            for item in (taken.labelItem, taken.fieldItem):
                if item is not None and item.widget() is not None:
                    doomed.append(item.widget())
        elif isinstance(lay, (QtWidgets.QGridLayout, _tables.TableLayout)) \
                and lay.indexOf(field) >= 0:
            # A drawn table tags each field's label ("l:<field_id>");
            # fields may have been moved away from their label, so trust
            # the tag over the position.
            tagged = [w for w in p.findChildren(QtWidgets.QLabel)
                      if w.property("_bl_cell_id") == f"l:{field_id}"]
            if tagged:
                doomed.extend(tagged)
            elif isinstance(lay, QtWidgets.QGridLayout):
                row, col, _, _ = lay.getItemPosition(lay.indexOf(field))
                label_item = lay.itemAtPosition(row, 0) if col > 0 else None
                if label_item is not None and isinstance(label_item.widget(), QtWidgets.QLabel):
                    doomed.append(label_item.widget())
            doomed.append(field)
        else:
            parent = field.parentWidget()
            # Inside the wrap QWidget we made for QVBoxLayout/QHBoxLayout
            doomed.append(parent if parent and parent is not p else field)
        # In/Out columns keep their header label in _io_labels (it sits
        # above the field, not beside it). Drop it here too, or the next
        # save reads .text() off a deleted QLabel.
        io = getattr(self, "_io_labels", {})
        if p is not None and field_id in io:
            here = [l for l in io[field_id] if p.isAncestorOf(l)]
            doomed.extend(l for l in here if l not in doomed)
            io[field_id] = [l for l in io[field_id] if l not in here]
            if not io[field_id]:
                del io[field_id]
        for w in doomed:
            if lay is not None:
                lay.removeWidget(w)
            w.hide(); w.deleteLater()

    def _pv_field_rebind(self, field, old_pv, new_pv):
        """Called by PVField / ValveField / ToggleField after the user
        changes a PV. Subscribes the new PV on the live engine AND
        propagates the change to the matching widget in every other tab
        so edits made in User Mode immediately reflect in Expert Mode
        (and vice-versa)."""
        if hasattr(self, '_pve') and new_pv:
            self._pve.monitor_async([new_pv])
        self._propagate_field_change(field)

    def _propagate_field_change(self, source):
        """Copy the full state of ``source`` onto every other field with
        the same field_id living in a sibling tab's copy of the same
        panel. Panel keys are ``"<Base>::<Tab>"`` so we match on the
        ``Base`` component."""
        fid = getattr(source, "field_id", None)
        if not fid:
            return
        # Locate the source's panel key.
        src_key = None
        for key, slot in self._pv_fields.items():
            if slot.get(fid) is source:
                src_key = key; break
        if src_key is None:
            return
        src_base = src_key.split("::")[0]
        # Snapshot source state for efficient copying.
        src_dict = source.get_pvs_dict() if hasattr(source, "get_pvs_dict") else None
        src_pv = getattr(source, "pv", None)

        for key, slot in self._pv_fields.items():
            if key == src_key:
                continue
            if key.split("::")[0] != src_base:
                continue
            sibling = slot.get(fid)
            if sibling is None or sibling is source:
                continue
            if src_dict is not None and hasattr(sibling, "set_pvs_dict"):
                sibling.set_pvs_dict(src_dict)
            elif src_pv is not None and hasattr(sibling, "pv"):
                sibling.pv = src_pv
            # If it's a simple sp/rb QLineEdit/QLabel inside the PVField,
            # mirror its text too so the other tab's view updates visually.
            if hasattr(source, "_inner") and hasattr(sibling, "_inner"):
                try:
                    s_txt = source._inner.text() if hasattr(source._inner, "text") else None
                except Exception:
                    s_txt = None
                if s_txt is not None:
                    try:
                        sibling._inner.blockSignals(True)
                        if hasattr(sibling._inner, "setText"):
                            sibling._inner.setText(s_txt)
                    except Exception:
                        pass
                    finally:
                        try: sibling._inner.blockSignals(False)
                        except Exception: pass

    def _create_tab(self, name):
        canvas = _TabCanvas()
        canvas.setAutoFillBackground(True)
        pal = canvas.palette(); pal.setColor(QtGui.QPalette.Window, QtGui.QColor("#000000")); canvas.setPalette(pal)
        scroll = QtWidgets.QScrollArea()
        scroll.setWidgetResizable(True)
        # Scrollbars appear only when the window is smaller than the panels
        # (small screens, or the edit-mode docks taking width).
        scroll.setHorizontalScrollBarPolicy(QtCore.Qt.ScrollBarAsNeeded)
        scroll.setVerticalScrollBarPolicy(QtCore.Qt.ScrollBarAsNeeded)
        scroll.setWidget(canvas)
        self.tab_widget.addTab(scroll, name); self._tab_canvases[name] = canvas
        return canvas

    def _tab_names(self):
        return [self.tab_widget.tabText(i) for i in range(self.tab_widget.count())]

    def _get_panel_tab(self, panel_key):
        return self._panel_tab_map.get(panel_key, _DEFAULT_TABS[0])

    def _peek_layout_flag(self, key: str, default=None):
        """Read one top-level key from the layout JSON without applying
        anything else. Returns `default` on any failure. Used by
        __init__ to decide layout-driven behaviour (e.g. _no_defaults)
        before the main _load_layout pass runs."""
        try:
            path = _lay_path()
            if not os.path.isfile(path):
                return default
            with open(path) as fh:
                data = json.load(fh)
            return data.get(key, default)
        except Exception:
            return default

    def _make_panel(self, title, w, h, tab_name):
        canvas = self._tab_canvases.get(tab_name)
        if canvas is None and self._tab_canvases:
            # Unknown tab (stale _tab_map entry): a parentless Panel would
            # pop up as its own top-level window. Use the first tab.
            print(f"[PANEL] no tab {tab_name!r} for {title!r}; using first tab")
            tab_name = self._tab_names()[0] if self._tab_names() \
                else next(iter(self._tab_canvases))
            canvas = self._tab_canvases[tab_name]
        key = self._unique_key(title, tab_name)
        p = Panel(title, key, canvas); p.resize(w, h)
        # Only call show() when Win itself is already visible (i.e.
        # this call came from a runtime action like + Widget or a
        # paste, not from load). During __init__/_load_layout, Win
        # isn't shown yet — showing a child then propagates over
        # X11/NoMachine as a top-level window for each panel until
        # the parent chain is fully realized. Panels created during
        # load get shown en-masse by _show_all_panels() below,
        # called on the first showEvent so every parent is ready.
        if self.isVisible():
            p.show()
        self._panels[key] = p; self._panel_tab_map[key] = tab_name
        return p, key

    def _show_all_panels(self):
        """Explicit show pass after the layout is fully built. Called
        from showEvent — before this fires, Panel.defer_show is True
        and every setVisible(True) is a no-op, so no panel can render
        as a top-level X window during construction. Here we flip the
        flag off and issue setVisible(True) for every panel in one
        pass with the full hierarchy realized."""
        Panel.defer_show = False
        for p in self._panels.values():
            p.setVisible(True)

    def showEvent(self, event):
        """First-show hook: after Qt has realized the widget hierarchy
        (Win + central + tab widget + canvases), show every panel that
        was deferred during __init__. Subsequent showEvent calls (Win
        minimize/restore etc.) also run this but it's a no-op since
        panels are already visible."""
        super().showEvent(event)
        self._show_all_panels()

    # ── panel preset registry ────────────────────────────────────────
    # Base-title → (builder method name, default width, default height).
    # Every panel currently built by _build_all_panels is listed here;
    # the widths/heights match what each section passes to _make_panel
    # (or, for Motor groups, the len(motors)*116 + 16 rule that the
    # loop computes per group). Informational for now — Phase 2 will
    # wire this into the load path.
    PANEL_PRESETS = {
        "Shutters":       ("_build_panel_shutters",      560, 170),
        "Beam":           ("_build_panel_beam_info",     350,  90),
        "Presets":        ("_build_panel_presets",       200,  80),
        "In / Out":       ("_build_panel_in_out",       1024,  70),
        "Energy":         ("_build_panel_energy",        380, 340),
        "Camera":         ("_build_panel_camera",        340, 180),
        "Crop":           ("_build_panel_crop",          360, 100),
        "Valves":         ("_build_panel_valves",        320, 120),
        "PLC Outputs":    ("_build_panel_plc_outputs",   320,  80),
        "BPM/EPID":       ("_build_panel_bpm_epid",      440, 110),
        "PV Save/Load":   ("_build_panel_pv_save_load",  360,  90),
        "Beam Status":    ("_build_panel_beam_status",   400, 100),
        "OPS Messages":   ("_build_panel_ops_messages",  400, 130),
        "Shaker":         ("_build_panel_shaker",        360, 400),
        "Launchers":      ("_build_panel_launchers",     560, 150),
        "Displays":       ("_build_panel_displays",      560, 150),
        "Schematic":      ("_build_panel_schematic",     500, 200),
        "ALL STOP":       ("_build_panel_all_stop",      160,  60),
    }

    # ── build all panels for one tab ─────────────────────────────────

    def _build_all_panels(self, tab_name):
        # Thin dispatcher. Section bodies were extracted (Phase 1) into
        # _build_panel_<name> methods; each takes tab_name and shares
        # bookkeeping (x, y, iy, ci, GAP) with its neighbours via
        # self._build_state. A dict was chosen over explicit params
        # because the extracted bodies are kept byte-for-byte identical
        # to the original section code and reference the bare names —
        # a dict lets each method unpack once at entry and repack any
        # modifications at exit without rewriting the body itself.
        self._build_state = {'x': 0, 'y': 0, 'GAP': 4, 'iy': 0, 'ci': 0}
        self._build_panel_shutters(tab_name)
        self._build_panel_beam_info(tab_name)
        self._build_panel_presets(tab_name)
        self._build_panel_in_out(tab_name)
        self._build_panel_energy(tab_name)
        self._build_panel_camera(tab_name)
        self._build_panel_crop(tab_name)
        self._build_panel_valves(tab_name)
        self._build_panel_plc_outputs(tab_name)
        self._build_panel_bpm_epid(tab_name)
        self._build_panel_pv_save_load(tab_name)
        self._build_panel_beam_status(tab_name)
        self._build_panel_ops_messages(tab_name)
        self._build_panel_shaker(tab_name)
        self._build_panel_launchers(tab_name)
        self._build_panel_displays(tab_name)
        self._build_panel_schematic(tab_name)
        self._build_panel_all_stop(tab_name)

    def _build_panel_shutters(self, tab_name):
        _st = self._build_state; x = _st['x']; y = _st['y']
        # --- Shutters (3 shutters horizontally; each column: name / status / Open+Close) ---
        p, _ = self._make_panel("Shutters", 560, 170, tab_name)
        lay = QtWidgets.QHBoxLayout(); lay.setContentsMargins(6, 22, 6, 6); lay.setSpacing(10)
        shutter_rows = [
            # (field_id, label, status PV, Open PV, Close PV, invert_status, on_value, off_value)
            # CLSD_PL records read 1=closed, so invert the on/off mapping.
            # Uniblitz is a single-PV binary toggle: 1=open, 0=closed — the
            # status PV is the same PV we write, no inversion needed.
            ("shtr_A", "A-Stn",    "PB:32ID:STA_A_FES_CLSD_PL", "32idb:rshtrA:Open.PROC",     "32idb:rshtrA:Close.PROC",   True,  1, 1),
            ("shtr_B", "B-Stn",    "PB:32ID:STA_B_SBS_CLSD_PL", "32idb:rshtrB:Open.PROC",     "32idb:rshtrB:Close.PROC",   True,  1, 1),
            ("shtr_U", "Uniblitz", "32idbTXM:uniblitz:control", "32idbTXM:uniblitz:control", "32idbTXM:uniblitz:control", False, "Open", "Close"),
        ]
        slot = self._pv_fields.setdefault(p.key, {})
        for fid, lbl, st_pv, o_pv, c_pv, inv, ov, ofv in shutter_rows:
            vf = ValveField(status_pv=st_pv, on_pv=o_pv, off_pv=c_pv, field_id=fid,
                            label_text=lbl, on_text="Open", off_text="Close",
                            status_on_text="OPEN", status_off_text="CLOSED",
                            on_value=ov, off_value=ofv,
                            pulse=False, invert_status=inv, vertical=True, parent=p)
            lay.addWidget(vf, 1)
            slot[fid] = vf
        p.setLayout(lay); p.setGeometry(x, y, 560, 170); x += 564
        _st['x'] = x

    def _build_panel_beam_info(self, tab_name):
        _st = self._build_state; x = _st['x']; y = _st['y']
        # --- Beam Info ---
        p, _ = self._make_panel("Beam", 350, 90, tab_name)
        bl = QtWidgets.QFormLayout(); bl.setContentsMargins(6, 20, 6, 4); bl.setSpacing(3)
        self._register_pv_fields(p, [
            ('rb', "I (mA):",  "beam_curr",  "S-DCCT:CurrentM",        dict(fmt=".2f")),
            ('rb', "Life:",    "beam_life",  "S-DCCT:LifetimeM",       dict(fmt=".1f")),
            ('rb', "Mode:",    "beam_mode",  "S:ActualMode",           {}),
            ('rb', "Und E:",   "beam_und_e", "S32ID:USID:EnergyM.VAL", dict(fmt=".3f")),
        ], bl)
        p.setLayout(bl); p.setGeometry(x, y, 350, 90); x += 354
        _st['x'] = x

    def _build_panel_presets(self, tab_name):
        _st = self._build_state; x = _st['x']; y = _st['y']
        # --- Presets ---
        p, _ = self._make_panel("Presets", 200, 80, tab_name)
        pl = QtWidgets.QHBoxLayout(); pl.setContentsMargins(6, 20, 6, 4); pl.setSpacing(4)
        # Presets are CfgButtons so they: (1) get duplicated when the panel
        # is duplicated, (2) are editable via right-click in edit mode,
        # (3) save/load through the normal _buttons path.
        p._cfg_btn_defaults = ("#27ae60", "#ffffff", 11)
        presets = [
            ("Nano",  "caput", "32id:TXMOptics:MoveAllIn 1"),
            ("Micro", "caput", "32id:TXMOptics:MoveAllOut 1"),
        ]
        p._default_btn_specs = presets
        bg_pr, fg_pr, fs_pr = p._cfg_btn_defaults
        for lbl, atype, action in presets:
            b = CfgButton(lbl, action_type=atype, action=action,
                          bg=bg_pr, fg=fg_pr, font_size=fs_pr, parent=p)
            b.setMinimumHeight(34)
            b.clicked.connect(
                lambda _=False, btn=b: self._on_preset_clicked(btn))
            pl.addWidget(b)
            p.custom_buttons.append(b)
        p.setLayout(pl); p.setGeometry(x, y, 200, 80)
        print(f"[PRESETS-BUILD] key={p.key!r} layout after setLayout: "
              f"{type(p.layout()).__name__ if p.layout() is not None else 'None'}")

    def _build_panel_in_out(self, tab_name):
        _st = self._build_state; y = _st['y']; GAP = _st['GAP']; ci = _st['ci']
        # --- In/Out ---
        iy = y + (0 if ci == 0 else 190 + GAP)
        p, _ = self._make_panel("In / Out", 760, 70, tab_name)
        iol = QtWidgets.QGridLayout(); iol.setContentsMargins(6, 18, 6, 4); iol.setSpacing(6)
        inout_rows = [
            ("io_sample",   "Sample",  "32id:TXMOptics:MoveSampleIn",     "32id:TXMOptics:MoveSampleOut"),
            ("io_phring",   "PhRing",  "32id:TXMOptics:MovePhaseRingIn",  "32id:TXMOptics:MovePhaseRingOut"),
            ("io_zp",       "ZP",      "32id:TXMOptics:MoveZonePlateIn",  "32id:TXMOptics:MoveZonePlateOut"),
            ("io_pinhole",  "Pinhole", "32id:TXMOptics:MovePinholeIn",    "32id:TXMOptics:MovePinholeOut"),
            ("io_cond",     "Cond",    "32id:TXMOptics:MoveCondenserIn",  "32id:TXMOptics:MoveCondenserOut"),
            ("io_bs",       "BS",      "32id:TXMOptics:MoveBeamstopIn",   "32id:TXMOptics:MoveBeamstopOut"),
            ("io_diff",     "Diff",    "32id:TXMOptics:MoveDiffuserIn",   "32id:TXMOptics:MoveDiffuserOut"),
        ]
        slot = self._pv_fields.setdefault(p.key, {})
        # Keep ALL In/Out label widgets across tabs so a rename applies
        # consistently everywhere. Indexed by fid → list of labels.
        if not hasattr(self, "_io_labels"):
            self._io_labels = {}
        for col, (fid, lbl, pv_in, pv_out) in enumerate(inout_rows):
            label = QtWidgets.QLabel(lbl)
            label.setAlignment(QtCore.Qt.AlignCenter)
            label.setContextMenuPolicy(QtCore.Qt.CustomContextMenu)
            label.customContextMenuRequested.connect(
                lambda _pos, f=fid: self._rename_io_label_by_fid(f))
            label.setToolTip("Right-click to rename")
            iol.addWidget(label, 0, col, alignment=QtCore.Qt.AlignCenter)
            self._io_labels.setdefault(fid, []).append(label)
            pf = PVField('btn_pair', "", fid, button_text="In/Out",
                         on_pv=pv_in, off_pv=pv_out, on_value=1, off_value=1, parent=p)
            iol.addWidget(pf, 1, col)
            slot[fid] = pf
        # A convenience launcher button (non-PV). Keep as plain button.
        bp = QtWidgets.QPushButton("PyStream"); bp.setFixedSize(90, 28)
        bp.setProperty("_bl_gui_id", "pystream")
        bp.setStyleSheet("background:#27ae60;color:#fff;font-weight:bold;font-size:10pt;border-radius:3px;")
        bp.clicked.connect(self._launch_pystream)
        iol.addWidget(bp, 0, len(inout_rows), 2, 1)
        # QGMax one-shot optimization — writes the request file that
        # pystream's background watcher picks up. The button polls the
        # response file to show live running/idle state.
        qgmax_btn = QtWidgets.QPushButton("QGMax")
        qgmax_btn.setProperty("_bl_gui_id", "qgmax")   # text changes while running
        qgmax_btn.setFixedSize(90, 28)
        qgmax_btn.clicked.connect(self._trigger_qgmax)
        iol.addWidget(qgmax_btn, 0, len(inout_rows) + 1, 2, 1)
        self._qgmax_btn = qgmax_btn
        # Only create the polling infrastructure once across both tabs.
        if not hasattr(self, "_qgmax_buttons"):
            self._qgmax_buttons = []
            self._qgmax_running = False
            self._qgmax_timer = QtCore.QTimer(self)
            self._qgmax_timer.setInterval(500)
            self._qgmax_timer.timeout.connect(self._poll_qgmax_status)
            self._qgmax_timer.start()
        self._qgmax_buttons.append(qgmax_btn)
        self._style_qgmax_button(qgmax_btn, running=False)

        # Harmonic Correction toggle — background 5s-tick worker that
        # nudges QG V away from a central bright spot when in Nano mode.
        # Independent of tomoscan / XANES / QGMax. Purely self-contained.
        harm_btn = QtWidgets.QPushButton("Harmonic Correction")
        harm_btn.setProperty("_bl_gui_id", "harmonic")  # text changes when ON
        harm_btn.setCheckable(True)
        harm_btn.setFixedSize(160, 28)
        harm_btn.toggled.connect(self._on_harmonic_toggled)
        iol.addWidget(harm_btn, 0, len(inout_rows) + 2, 2, 1)
        if not hasattr(self, "_harmonic_buttons"):
            self._harmonic_buttons = []
        self._harmonic_buttons.append(harm_btn)
        self._style_harmonic_button(harm_btn, on=False)

        p.setLayout(iol); p.setGeometry(0, iy, 1024, 70)
        _st['iy'] = iy

    _PYSTREAM_CMD_DEFAULT = "/home/beams/USERTXM/scripts/start_pystream.sh"

    def _launch_pystream(self):
        # Override with $BL_GUI_PYSTREAM_CMD on hosts where the 32-ID
        # script doesn't exist. An exception escaping a Qt slot aborts
        # the whole GUI under PyQt5, so failures go to the status bar.
        import shlex
        cmd = os.environ.get("BL_GUI_PYSTREAM_CMD") or self._PYSTREAM_CMD_DEFAULT
        try:
            subprocess.Popen(shlex.split(cmd), start_new_session=True,
                             stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL)
        except Exception as e:  # noqa: BLE001
            print(f"[PYSTREAM] launch failed ({cmd!r}): {e}")
            self.statusBar().showMessage(f"PyStream launch failed: {e}", 6000)

    def _build_panel_energy(self, tab_name):
        _st = self._build_state; GAP = _st['GAP']
        # --- Energy ---
        p, _ = self._make_panel("Energy", 380, 300, tab_name)
        el = QtWidgets.QFormLayout(); el.setContentsMargins(6, 22, 6, 6); el.setSpacing(4)

        # Top row: big Energy setpoint + Bragg readback + Go button all on
        # the same line — this is the main user-facing control so they must
        # be easy to read and act on without hunting for a separate button.
        slot = self._pv_fields.setdefault(p.key, {})
        energy_sp = PVField(kind='sp', pv="32id:TXMOptics:Energy",
                            field_id="energy_sp", placeholder="keV",
                            fmt=".3f", parent=p)
        bragg_rb  = PVField(kind='rb', pv="32ida:BraggERdbkAO",
                            field_id="bragg_rbv", fmt=".3f", parent=p)
        energy_go = PVField(kind='btn', pv="32id:TXMOptics:EnergySet",
                            field_id="energy_set",
                            button_text="Go", button_value=1, parent=p)
        energy_sp._inner.setMinimumHeight(36)
        energy_sp._inner.setStyleSheet(
            "QLineEdit{background:#2c3e50;color:#ecf0f1;"
            "border:1px solid #3498db;border-radius:3px;"
            "padding:4px 8px;font-weight:bold;font-size:15pt;font-family:'Liberation Mono','DejaVu Sans Mono',monospace;}"
            "QLineEdit:focus{background:#34495e;border:1px solid #5dade2;}")
        bragg_rb._inner.setMinimumHeight(36)
        bragg_rb._inner.setStyleSheet(
            "color:#2ecc71;background:transparent;font-weight:bold;font-size:15pt;font-family:'Liberation Mono','DejaVu Sans Mono',monospace;padding:4px 6px;")
        energy_go._inner.setMinimumHeight(36)
        energy_go._inner.setStyleSheet(
            "background:#27ae60;color:#fff;font-weight:bold;font-size:13pt;"
            "border:1px solid #2ecc71;border-radius:3px;padding:4px 16px;")
        row = QtWidgets.QWidget()
        hl = QtWidgets.QHBoxLayout(row); hl.setContentsMargins(0, 0, 0, 0); hl.setSpacing(6)
        hl.addWidget(energy_sp, 1); hl.addWidget(bragg_rb, 1); hl.addWidget(energy_go, 0)
        el.addRow("Energy (keV):", row)
        slot["energy_sp"] = energy_sp
        slot["bragg_rbv"] = bragg_rb
        slot["energy_set"] = energy_go
        # Replace Go's default caput with a handler that first falls back to
        # the ZP calibration plugin when both EPICS cal-file PVs are blank.
        try: energy_go._inner.clicked.disconnect()
        except TypeError: pass
        energy_go._inner.clicked.connect(self._on_set_energy)
        # Enforce 6.5-12 keV range on the SP: hijack returnPressed so
        # out-of-range values never reach caput.
        try: energy_sp._inner.returnPressed.disconnect()
        except TypeError: pass
        energy_sp._inner.returnPressed.connect(
            lambda e=energy_sp: self._on_energy_sp_return(e))
        energy_sp._inner.setToolTip("Allowed range: 6.5 – 12 keV")

        # --- Element quick-select (K / L3 edges in the mono range) ---
        # Combo of XANES edges + Move button. Move sets the SP to the
        # selected edge energy, triggers the standard energy move (same
        # handler the Go button uses, so Use Calibration is honored),
        # then auto-fires QGMax once EnergyBusy clears.
        elem_row = QtWidgets.QWidget()
        elem_hl = QtWidgets.QHBoxLayout(elem_row)
        elem_hl.setContentsMargins(0, 0, 0, 0); elem_hl.setSpacing(6)
        elem_cmb = QtWidgets.QComboBox()
        elem_cmb.setStyleSheet(
            "QComboBox{background:#2c3e50;color:#ecf0f1;"
            "border:1px solid #3498db;border-radius:3px;padding:4px 6px;"
            "font-weight:bold;font-size:11pt;font-family:'Liberation Mono','DejaVu Sans Mono',monospace;}"
            "QComboBox::drop-down{border:0;}"
            "QComboBox QAbstractItemView{background:#2c3e50;color:#ecf0f1;"
            "selection-background-color:#1e5a8e;}")
        for lbl, kev in XANES_EDGES:
            elem_cmb.addItem(f"{lbl}   {kev:.3f} keV", userData=kev)
        elem_cmb.setToolTip("Pick an element edge; press Move to drive "
                            "energy there and auto-run QGMax.")
        elem_move_btn = QtWidgets.QPushButton("Move")
        elem_move_btn.setMinimumHeight(32)
        elem_move_btn.setStyleSheet(
            "background:#ae5207;color:#fff;font-weight:bold;font-size:11pt;"
            "border:1px solid #d35400;border-radius:3px;padding:4px 14px;")
        elem_move_btn.setToolTip("Set energy SP to the selected edge, "
                                 "trigger the mono move, then run QGMax "
                                 "when the mono settles.")
        elem_move_btn.clicked.connect(
            lambda _=False, c=elem_cmb: self._on_element_move(c))
        elem_hl.addWidget(elem_cmb, 1); elem_hl.addWidget(elem_move_btn, 0)
        el.addRow("Element:", elem_row)

        # Every remaining field is a PVField with a stable id → right-click
        # allows per-beamline PV reassignment, and the PV is persisted in
        # layout.json.
        energy_fields = [
            ('sp',  "Detune (eV):",  "energy_detune",   "32id:TXMOptics:EnergyDetune",             {}),
            ('sp',  "Cal File 1:",   "energy_calfile1", "32id:TXMOptics:EnergyCalibrationFileOne", dict(placeholder="calib file 1")),
            ('sp',  "Cal File 2:",   "energy_calfile2", "32id:TXMOptics:EnergyCalibrationFileTwo", dict(placeholder="calib file 2")),
        ]
        self._register_pv_fields(p, energy_fields, el)

        # Busy indicator (LED — green when EnergyBusy != 0)
        self._register_pv_fields(p, [
            ('led', "Busy:", "energy_busy_led", "32id:TXMOptics:EnergyBusy", {}),
        ], el)

        # Use Calibration — single state-aware toggle button. Colour = current
        # state (green/ON = using calibration, red/OFF = not). Button text
        # describes what clicking will do.
        use_calib = ToggleField(
            status_pv="32id:TXMOptics:EnergyUseCalibration",
            open_pv="32id:TXMOptics:EnergyUseCalibration",
            close_pv="32id:TXMOptics:EnergyUseCalibration",
            field_id="energy_usecalib",
            label_text="",
            open_text="YES",          # shown when state is ON (green)
            close_text="NO",          # shown when state is OFF (red)
            open_value="Yes", close_value="No",
            state_label=True,
            parent=p,
        )
        use_calib.name_lbl.hide()
        el.addRow("Use Calib:", use_calib)
        self._pv_fields[p.key]["energy_usecalib"] = use_calib

        # Zone-plate / energy calibration table (opens the external xanes_gui
        # GUI_2D window). Kept as a plain launcher button — no PV binding.
        from .beamlines.bl32id import xanes_calib
        calib_btn = QtWidgets.QPushButton("ZP Calibration...")
        calib_btn.setStyleSheet(
            "background:#1e5a8e;color:#fff;font-weight:bold;font-size:9pt;"
            "border:1px solid #2980b9;border-radius:3px;padding:4px 10px;")
        calib_btn.clicked.connect(lambda: xanes_calib.launch(self))
        el.addRow("Calibration:", calib_btn)

        # Cal files: a ± range spinbox (persisted in the calibration
        # config JSON) + a button to generate the two Energy_*keV.txt
        # files from the ZP calibration table without triggering EnergySet.
        range_spin = QtWidgets.QDoubleSpinBox()
        range_spin.setDecimals(3)
        range_spin.setRange(0.001, 50.0)
        range_spin.setSingleStep(0.05)
        range_spin.setSuffix(" keV")
        try:
            _initial_range = float(xanes_calib.load_config().get(
                "range_keV", xanes_calib.DEFAULT_RANGE_KEV))
        except Exception:
            _initial_range = xanes_calib.DEFAULT_RANGE_KEV
        range_spin.setValue(_initial_range)
        range_spin.valueChanged.connect(self._on_cal_range_changed)
        range_spin.setToolTip("Half-width used when generating cal files: "
                              "low file at E−range, high file at E+range.")
        el.addRow("Range ± (keV):", range_spin)
        self._cal_range_spin = range_spin

        gen_btn = QtWidgets.QPushButton("Generate Cal Files")
        gen_btn.setStyleSheet(
            "background:#8e44ad;color:#fff;font-weight:bold;font-size:9pt;"
            "border:1px solid #9b59b6;border-radius:3px;padding:4px 10px;")
        gen_btn.setToolTip(
            "Writes Energy_<E±range>keV.txt files from the ZP calibration "
            "table and sets EnergyCalibrationFileOne/Two. Does NOT change "
            "energy.")
        gen_btn.clicked.connect(self._apply_zp_calib_from_plugin)
        el.addRow("Cal Files:", gen_btn)

        p.setLayout(el); p.setGeometry(700 + GAP, 84 + GAP, 380, 340)

    def _build_panel_camera(self, tab_name):
        _st = self._build_state; GAP = _st['GAP']
        # --- Camera ---
        p, _ = self._make_panel("Camera", 340, 180, tab_name)
        cl = QtWidgets.QFormLayout(); cl.setContentsMargins(6, 22, 6, 6); cl.setSpacing(4)
        # Start + Stop as a two-button ValveField in highlight mode so the
        # currently-active side is bright and the other dim.
        cam_slot = self._pv_fields.setdefault(p.key, {})
        cam_run = ValveField(
            status_pv="32idbSP1:cam1:Acquire",
            on_pv="32idbSP1:cam1:Acquire",
            off_pv="32idbSP1:cam1:Acquire",
            field_id="cam_run",
            label_text="",
            on_text="Start", off_text="Stop",
            on_value=1, off_value=0,
            pulse=False, btn_width=80,
            highlight_buttons=True, parent=p,
        )
        cam_run.name_lbl.hide()
        cl.addRow("Acquire:", cam_run)
        cam_slot["cam_run"] = cam_run
        self._register_pv_fields(p, [
            ('sp',  "Exp (s):",  "cam_exp_sp",   "32idbSP1:cam1:AcquireTime",     dict(placeholder="sec")),
            ('rb',  "Size X:",   "cam_sizex",    "32idbSP1:cam1:SizeX_RBV",       {}),
            ('rb',  "Size Y:",   "cam_sizey",    "32idbSP1:cam1:SizeY_RBV",       {}),
            ('sp',  "Bin X:",    "cam_binx",     "32idbSP1:cam1:BinX",            dict(placeholder="1")),
            ('sp',  "Bin Y:",    "cam_biny",     "32idbSP1:cam1:BinY",            dict(placeholder="1")),
        ], cl)
        # Make the exposure-time field noticeably bigger (main user control).
        exp_edit = cam_slot['cam_exp_sp']._inner
        exp_edit.setMinimumHeight(32)
        exp_edit.setStyleSheet(
            "QLineEdit{background:#2c3e50;color:#ecf0f1;"
            "border:1px solid #3498db;border-radius:3px;"
            "padding:4px 8px;font-weight:bold;font-size:14pt;font-family:'Liberation Mono','DejaVu Sans Mono',monospace;}"
            "QLineEdit:focus{background:#34495e;border:1px solid #5dade2;}")
        # AreaDetector binning needs SizeX/SizeY to be recomputed from the
        # sensor's max size when BinX/BinY change. PVField's default 'sp'
        # returnPressed handler does its OWN caput_bg for BinX (into the
        # 16-worker unordered pool) — that races with our ordered apply
        # thread. Disconnect it here so ONLY our _apply_cam_binning runs,
        # and _apply_cam_binning does the BinX caput itself in the right
        # order (MinX=0 → BinX → wait → SizeX=new MaxSize).
        for _name in ('cam_binx', 'cam_biny'):
            try:
                cam_slot[_name]._inner.returnPressed.disconnect()
            except (TypeError, RuntimeError):
                pass
            cam_slot[_name]._inner.returnPressed.connect(self._apply_cam_binning)
        cam_slot['cam_exp_sp'].committed.connect(self._on_exposure_committed)
        p.setLayout(cl); p.setGeometry(700 + GAP + 344, 84 + GAP, 340, 180)

    def _build_panel_crop(self, tab_name):
        _st = self._build_state; GAP = _st['GAP']; iy = _st['iy']
        # --- Crop ---
        p, _ = self._make_panel("Crop", 360, 100, tab_name)
        crl = QtWidgets.QGridLayout(); crl.setContentsMargins(6, 22, 6, 4); crl.setSpacing(4)
        crop_rows = [
            ("crop_L", "L:", "32id:TXMOptics:CropLeft"),
            ("crop_R", "R:", "32id:TXMOptics:CropRight"),
            ("crop_T", "T:", "32id:TXMOptics:CropTop"),
            ("crop_B", "B:", "32id:TXMOptics:CropBottom"),
        ]
        slot = self._pv_fields.setdefault(p.key, {})
        for col, (fid, lbl, pv) in enumerate(crop_rows):
            crl.addWidget(QtWidgets.QLabel(lbl), 0, col, alignment=QtCore.Qt.AlignCenter)
            f = PVField('sp', pv, fid, placeholder=lbl[0], parent=p)
            crl.addWidget(f, 1, col)
            slot[fid] = f
        apply_f = PVField('btn', "32id:TXMOptics:Crop", "crop_apply",
                          button_text="Apply", button_value=1, parent=p)
        crl.addWidget(apply_f, 1, len(crop_rows))
        slot["crop_apply"] = apply_f
        p.setLayout(crl); p.setGeometry(700 + GAP, iy, 360, 100)

    def _build_panel_valves(self, tab_name):
        _st = self._build_state; GAP = _st['GAP']; iy = _st['iy']
        # --- Valves ---
        p, _ = self._make_panel("Valves", 320, 120, tab_name)
        vl = QtWidgets.QVBoxLayout(); vl.setContentsMargins(6, 22, 6, 4); vl.setSpacing(3)
        valve_rows = [
            # (field_id,       label,       status PV,             On PV,                  Off PV)
            ("valve_all",       "all",       "32idbSoft:PLC1:C1", "32idbSoft:PLC1:oC21", "32idbSoft:PLC1:oC31"),
            ("valve_granite_x", "Granite X", "32idbSoft:PLC1:C2", "32idbSoft:PLC1:oC22", "32idbSoft:PLC1:oC32"),
            ("valve_granite_y", "Granite Y", "32idbSoft:PLC1:C3", "32idbSoft:PLC1:oC23", "32idbSoft:PLC1:oC33"),
        ]
        slot = self._pv_fields.setdefault(p.key, {})
        for fid, lbl, st, on, off in valve_rows:
            vf = ValveField(status_pv=st, on_pv=on, off_pv=off, field_id=fid,
                            label_text=lbl, parent=p)
            vl.addWidget(vf)
            slot[fid] = vf
        p.setLayout(vl); p.setGeometry(1004 + GAP, iy, 320, 120)

    def _build_panel_plc_outputs(self, tab_name):
        _st = self._build_state; GAP = _st['GAP']; iy = _st['iy']
        # --- PLC Outputs (analog) ---
        p, _ = self._make_panel("PLC Outputs", 320, 80, tab_name)
        plc_form = QtWidgets.QFormLayout(); plc_form.setContentsMargins(6, 22, 6, 6); plc_form.setSpacing(4)
        plc_fields = [
            ('sp', "AO1 set (V):", "plc_ao1_sp", "32idbSoft:PLC1:ao1", dict(placeholder="0–10")),
            ('rb', "AO1 RBV:",     "plc_ao1_rb", "32idbSoft:PLC1:ao1", {}),
        ]
        self._register_pv_fields(p, plc_fields, plc_form)
        p.setLayout(plc_form); p.setGeometry(1004 + GAP, iy + 114, 320, 80)

    def _build_panel_bpm_epid(self, tab_name):
        _st = self._build_state; GAP = _st['GAP']; iy = _st['iy']
        # --- BPM/EPID ---
        p, _ = self._make_panel("BPM/EPID", 440, 110, tab_name)
        epl = QtWidgets.QGridLayout(); epl.setContentsMargins(6, 22, 6, 4); epl.setSpacing(3)
        epl.addWidget(QtWidgets.QLabel("Axis"),     0, 0, alignment=QtCore.Qt.AlignCenter)
        epl.addWidget(QtWidgets.QLabel("Setpoint"), 0, 1, alignment=QtCore.Qt.AlignCenter)
        epl.addWidget(QtWidgets.QLabel("Current"),  0, 2, alignment=QtCore.Qt.AlignCenter)
        epl.addWidget(QtWidgets.QLabel("FB"),       0, 3, alignment=QtCore.Qt.AlignCenter)
        slot = self._pv_fields.setdefault(p.key, {})
        bpm_rows = [
            ("bpm_H", "Horiz", "32idbSoft:epidH"),
            ("bpm_V", "Vert",  "32idbSoft:epidV"),
        ]
        for i, (fid, ax, base) in enumerate(bpm_rows, 1):
            epl.addWidget(QtWidgets.QLabel(f"{ax}:"), i, 0)
            sp = PVField('sp',  f"{base}.VAL",  f"{fid}_sp", parent=p); epl.addWidget(sp, i, 1); slot[f"{fid}_sp"] = sp
            rb = PVField('rb',  f"{base}.CVAL", f"{fid}_rb", fmt=".3f", parent=p); epl.addWidget(rb, i, 2); slot[f"{fid}_rb"] = rb
            fb = PVField('cmb', f"{base}:on",   f"{fid}_fb", choices=["Off", "On"], parent=p); epl.addWidget(fb, i, 3); slot[f"{fid}_fb"] = fb
        p.setLayout(epl); p.setGeometry(700 + GAP, iy + 64, 440, 110)

    def _build_panel_pv_save_load(self, tab_name):
        _st = self._build_state; GAP = _st['GAP']; iy = _st['iy']
        # --- PV Save/Load ---
        p, _ = self._make_panel("PV Save/Load", 360, 90, tab_name)
        pvl = QtWidgets.QFormLayout(); pvl.setContentsMargins(6, 22, 6, 4); pvl.setSpacing(4)
        self._register_pv_fields(p, [
            ('sp', "Filename:", "pvsr_file", "32id:TXMOptics:FileAllPVs", dict(placeholder="config file path")),
        ], pvl)
        btn_row = QtWidgets.QHBoxLayout(); btn_row.setSpacing(6)
        btn_row.addWidget(_act("Save", lambda: caput_bg("32id:TXMOptics:SaveAllPVs", 1)))
        btn_row.addWidget(_act("Load", lambda: caput_bg("32id:TXMOptics:LoadAllPVs", 1)))
        pvl.addRow(btn_row)
        p.setLayout(pvl); p.setGeometry(1104 + GAP, iy + 64, 360, 90)

    def _build_panel_beam_status(self, tab_name):
        _st = self._build_state; GAP = _st['GAP']; iy = _st['iy']
        # --- Beam Status ---
        p, _ = self._make_panel("Beam Status", 400, 100, tab_name)
        bsl = QtWidgets.QFormLayout(); bsl.setContentsMargins(6, 22, 6, 4); bsl.setSpacing(3)
        self._register_pv_fields(p, [
            ('rb', "Desired Mode:", "bs_desired_mode", "S:DesiredMode",                {}),
            ('rb', "Actual Mode:",  "bs_actual_mode",  "S:ActualMode",                 {}),
            ('rb', "Inj Period:",   "bs_inj_period",   "S-INJ:InjectionPeriodCounterM", dict(fmt=".2f")),
        ], bsl)
        p.setLayout(bsl); p.setGeometry(700 + GAP, iy + 168, 400, 100)

    def _build_panel_ops_messages(self, tab_name):
        _st = self._build_state; GAP = _st['GAP']; iy = _st['iy']
        # --- OPS Messages ---
        p, _ = self._make_panel("OPS Messages", 400, 130, tab_name)
        opl = QtWidgets.QFormLayout(); opl.setContentsMargins(6, 20, 6, 4); opl.setSpacing(1)
        self._register_pv_fields(p, [
            ('rb', f"msg {i}:", f"ops_msg{i}", f"OPS:message{i}", {}) for i in range(1, 7)
        ], opl)
        p.setLayout(opl); p.setGeometry(700 + GAP, iy + 272, 400, 130)

    def _build_panel_shaker(self, tab_name):
        _st = self._build_state; GAP = _st['GAP']; iy = _st['iy']
        # --- Shaker ---
        p, _ = self._make_panel("Shaker", 360, 360, tab_name)
        skl = QtWidgets.QFormLayout(); skl.setContentsMargins(6, 22, 6, 4); skl.setSpacing(4)
        shaker_fields = [
            # Shared
            ('sp',  "Frequency:",      "shaker_freq",    "32idbShaker:shaker:frequency.VAL",    dict(placeholder="Hz")),
            ('sp',  "Time / Point:",   "shaker_time",    "32idbShaker:shaker:timePerPoint.VAL", dict(placeholder="s")),
            ('sp',  "Num Points:",     "shaker_npts",    "32idbShaker:shaker:numPoints.VAL",    {}),
            # Function type — mbbo (Circle / Lissajous). Extra live states arrive
            # from the PV itself get added dynamically by the combo.
            ('cmb', "Function:",       "shaker_menu",    "32idbShaker:shakerMenu",              dict(choices=["Lissajous", "Circle"])),
            # Channel A
            ('sp',  "A: Amp Mult:",    "shaker_A_amp",   "32idbShaker:shaker:A:ampMult.VAL",    {}),
            ('sp',  "A: Amp Offset:",  "shaker_A_off",   "32idbShaker:shaker:A:ampOffset.VAL",  {}),
            ('sp',  "A: Phase Shift:", "shaker_A_phase", "32idbShaker:shaker:A:phaseShift.VAL", {}),
            # Channel B
            ('sp',  "B: Amp Mult:",    "shaker_B_amp",   "32idbShaker:shaker:B:ampMult",        {}),
            ('sp',  "B: Amp Offset:",  "shaker_B_off",   "32idbShaker:shaker:B:ampOffset.VAL",  {}),
            ('sp',  "B: Freq Mult:",   "shaker_B_fmult", "32idbShaker:shaker:B:freqMult.VAL",   {}),
        ]
        self._register_pv_fields(p, shaker_fields, skl)
        # Auto-follow: any change of the camera exposure (AcquireTime_RBV)
        # sets frequency = cycles / exposure. Frequency stays editable;
        # untick Auto to stop.
        sync_w = QtWidgets.QWidget(p)
        sync_l = QtWidgets.QHBoxLayout(sync_w); sync_l.setContentsMargins(0, 0, 0, 0); sync_l.setSpacing(6)
        auto_chk = QtWidgets.QCheckBox("Auto")
        auto_chk.setToolTip("Set Frequency = cycles / exposure whenever the camera "
                            "exposure changes — from this GUI, TomoScan (e.g. a "
                            "different flat-field exposure), pystream or XANES "
                            f"(capped at {_SHAKER_AUTO_MAX_HZ:g} Hz; typed "
                            "frequencies are not capped). Untick to stop.")
        auto_chk.setStyleSheet("color:#e0e0e0;")
        cycles = QtWidgets.QSpinBox()
        cycles.setRange(1, 1000)
        cycles.setSuffix(" cycles / exposure")
        cycles.setToolTip("Shaker cycles per exposure (Frequency = cycles / exposure).")
        auto_chk.setChecked(self._shaker_sync["enabled"])
        cycles.setValue(self._shaker_sync["cycles"])
        auto_chk.toggled.connect(lambda on: self._set_shaker_sync(enabled=on))
        cycles.valueChanged.connect(lambda n: self._set_shaker_sync(cycles=n))
        sync_l.addWidget(auto_chk); sync_l.addWidget(cycles, 1)
        skl.insertRow(1, "From exposure:", sync_w)
        self._shaker_sync_widgets.append((auto_chk, cycles))
        # Run / Stop as a two-button pair. highlight_buttons=True makes
        # the active side bright and the inactive one dim so you can see
        # the current state at a glance.
        shaker_run = ValveField(
            status_pv="32idbShaker:shaker:run",
            on_pv="32idbShaker:shaker:run",
            off_pv="32idbShaker:shaker:run",
            field_id="shaker_run",
            label_text="",
            on_text="Run", off_text="Stop",
            on_value=1, off_value=0,
            pulse=False, btn_width=80,
            highlight_buttons=True, parent=p,
        )
        shaker_run.name_lbl.hide()
        skl.addRow("Shaker:", shaker_run)
        self._pv_fields[p.key]["shaker_run"] = shaker_run
        p.setLayout(skl); p.setGeometry(1104 + GAP, iy + 168, 360, 400)

    def _build_panel_launchers(self, tab_name):
        _st = self._build_state; iy = _st['iy']
        # --- Launchers ---
        p, _ = self._make_panel("Launchers", 560, 150, tab_name)
        ll2 = QtWidgets.QGridLayout(); ll2.setContentsMargins(6, 22, 6, 6); ll2.setSpacing(5)
        p._grid_cols = 4  # used by _load_layout to restore positions
        # Panel-wide CfgButton defaults (bg, fg, font_size). _load_layout
        # re-applies these after loading saved buttons so stale saved colors
        # can't override the current visual scheme.
        p._cfg_btn_defaults = ("#2980b9", "#ffffff", 10)
        p._default_btn_specs = []  # populated below — used on load to auto-fill
                                    # any default buttons missing from the user's
                                    # saved list (so new defaults appear for users
                                    # with existing saves).
        launchers = [
            ("ImageJ","/home/beams/USERTXM/Software/ImageJ/ImageJ.sh"),
            ("Detector","/home/beams/USERTXM/epics/synApps/support/32idbSP1/iocBoot/ioc32idbSP1/softioc/32idbSP1.sh medm"),
            ("Blackfly","/home/beams/USERTXM/epics/synApps/support/32idbSP2/iocBoot/ioc32idbSP2/softioc/32idbSP2.sh medm"),
            ("IOCs","medm -x /home/beams/USERTXM/scripts/iocs_start.adl &"),
            ("32ID Main","/home/beams/USERTXM/start_caQtDM_32id"),
            ("Web IOCs","/home/beams/USERTXM/scripts/ioc_page.sh"),
            ("Web Cams","firefox 10.54.102.97 &"),
            ("Shaker","/net/s32dserv/xorApps/epics/synApps_6_3/ioc/32idbShaker/start_MEDM_32idbShaker")]
        bg_l, fg_l, fs_l = p._cfg_btn_defaults
        p._default_btn_specs = list(launchers)
        for i, (lbl, cmd) in enumerate(launchers):
            b = CfgButton(lbl, action_type="shell", action=cmd,
                          bg=bg_l, fg=fg_l, font_size=fs_l, parent=p)
            b.setMinimumHeight(34)
            ll2.addWidget(b, i // 4, i % 4)
            p.custom_buttons.append(b)
        p.setLayout(ll2); p.setGeometry(0, iy + 64, 560, 150)

    def _build_panel_displays(self, tab_name):
        _st = self._build_state; iy = _st['iy']
        # --- Displays ---
        p, _ = self._make_panel("Displays", 560, 150, tab_name)
        dl = QtWidgets.QGridLayout(); dl.setContentsMargins(6, 22, 6, 6); dl.setSpacing(5)
        p._grid_cols = 3  # used by _load_layout to restore positions
        p._cfg_btn_defaults = ("#27ae60", "#ffffff", 10)
        p._default_btn_specs = []  # filled right below
        displays = [
            ("XANES","medm -x -macro 'P=32id:,R=TXMOptics:' /home/beams19/USERTXM/epics/synApps/support/txmoptics/txmOpticsApp/op/adl/xanes.adl &"),
            ("Furnace","medm -x /home/beams19/USERTXM/epics/synApps/support/txmoptics/txmOpticsApp/op/adl/Furnace.adl &"),
            ("DCM Motors","medm -x -macro 'P=32ida:,P1=32idb:,M1=m1,M2=m2,M3=m3,M4=m4,M5=m5,M6=m6,M7=m7,M8=m8,M9=m5' /home/beams19/USERTXM/epics/synApps/support/txmoptics/txmOpticsApp/op/adl/dcm_motors9.adl &"),
            ("IOC Setup","medm -x -macro 'P=32id:,R=TXMOptics:' /home/beams19/USERTXM/epics/synApps/support/txmoptics/txmOpticsApp/op/adl/txmOptics_extended.adl &"),
            ("TomoScan","medm -x -macro 'P=32id:,R=TomoScan:,BEAMLINE=tomoScan_32ID' /home/beams19/USERTXM/epics/synApps/support/tomoscan/tomoScanApp/op/adl/tomoScan_32ID_main.adl &"),
            ("TomoStep","medm -x -macro 'P=32id:,R=TomoScanStep:,BEAMLINE=tomoScanStep_32ID' /home/beams19/USERTXM/epics/synApps/support/tomoscan/tomoScanApp/op/adl/tomoScan_32ID_main.adl &"),
            ("TomoStream","medm -x -macro 'P=32id:,R=TomoScanStream:,BEAMLINE=tomoScanStream_32ID' /home/beams19/USERTXM/epics/synApps/support/tomoscan/tomoScanApp/op/adl/tomoScan_32ID_main.adl &"),
            ("CSS/BPM","/net/s32dserv/xorApps/epics/synApps_6_0/ioc/32idcBPM/iocBoot/iocbpm/32idcBPM.sh css"),
            ("Softglue","medm -x -macro 'P=32idSoftGlueZynq:' /home/beams19/USERTXM/epics/synApps/support/softGlueZynq/softGlueZynqApp/op/adl/softGlueZynq_top.adl &")]
        bg_d, fg_d, fs_d = p._cfg_btn_defaults
        p._default_btn_specs = list(displays)
        for i, (lbl, cmd) in enumerate(displays):
            b = CfgButton(lbl, action_type="shell", action=cmd,
                          bg=bg_d, fg=fg_d, font_size=fs_d, parent=p)
            b.setMinimumHeight(34)
            p.custom_buttons.append(b)
            dl.addWidget(b, i // 3, i % 3)
        p.setLayout(dl); p.setGeometry(0, iy + 220, 560, 150)

    def _build_panel_schematic(self, tab_name):
        _st = self._build_state; iy = _st['iy']
        # --- Schematic ---
        if os.path.isfile(_IMG):
            pix = QtGui.QPixmap(_IMG); pw = min(500, pix.width())
            ph = int(pix.height() * pw / pix.width()) + 24
            p, _ = self._make_panel("Schematic", pw, ph, tab_name)
            il = QtWidgets.QVBoxLayout(); il.setContentsMargins(4, 20, 4, 4)
            img = QtWidgets.QLabel(); img.setPixmap(pix); img.setScaledContents(True); img.setMinimumSize(100, 60)
            il.addWidget(img); p.setLayout(il); p.setGeometry(504, iy + 64, pw, ph)

    def _build_panel_all_stop(self, tab_name):
        # --- ALL STOP (as a movable panel) ---
        p, _ = self._make_panel("ALL STOP", 160, 60, tab_name)
        asl = QtWidgets.QVBoxLayout(); asl.setContentsMargins(4, 20, 4, 4)
        astop = QtWidgets.QPushButton("ALL STOP")
        astop.setStyleSheet("background:#c0392b;color:#fff;font-weight:bold;font-size:14pt;border:2px solid #e74c3c;border-radius:4px;padding:4px;")
        astop.setSizePolicy(QtWidgets.QSizePolicy.Expanding, QtWidgets.QSizePolicy.Expanding)
        astop.clicked.connect(self._on_all_stop)
        asl.addWidget(astop); p.setLayout(asl)
        p.setGeometry(938, 0, 160, 60)

    # ── panel operations ─────────────────────────────────────────────

    def _move_panel_to_tab(self, panel_key, target_tab):
        panel = self._panels.get(panel_key)
        if not panel: return
        target_canvas = self._tab_canvases.get(target_tab)
        if not target_canvas: return
        geo = panel.geometry()
        panel.setParent(target_canvas)
        panel.setGeometry(10, 10, geo.width(), geo.height())
        panel.show(); panel.set_edit(self._edit_mode)
        # Update key mapping
        old_key = panel_key
        new_key = panel_key.rsplit("::", 1)[0] + f"::{target_tab}"
        if new_key in self._panels and new_key != old_key:
            self._next_panel_id += 1
            base = panel_key.rsplit("::", 1)[0].split("#")[0]
            new_key = f"{base}#{self._next_panel_id}::{target_tab}"
        self._rekey_panel(old_key, new_key)
        self._panel_tab_map[new_key] = target_tab
        for i in range(self.tab_widget.count()):
            if self.tab_widget.tabText(i) == target_tab:
                self.tab_widget.setCurrentIndex(i); break

    def _duplicate_panel(self, panel_key):
        """Duplicate a panel on the same tab, cloning motor cards and custom buttons.
        The original panel remains untouched; the copy is placed below/right of it."""
        panel = self._panels.get(panel_key)
        if not panel:
            return
        tab_name = self._panel_tab_map.get(panel_key, _DEFAULT_TABS[0])
        canvas = self._tab_canvases.get(tab_name)
        if not canvas:
            return

        # Snapshot everything we need from the original *before* touching it,
        # so any later Qt parent/layout operations cannot affect the source.
        geo = panel.geometry()
        base_title = panel.title_text()
        src_layout = panel.layout()
        is_horizontal = isinstance(src_layout, QtWidgets.QHBoxLayout)

        # Collect original MCs in visual (layout) order, not findChildren order.
        src_mcs = []
        if src_layout is not None:
            for i in range(src_layout.count()):
                item = src_layout.itemAt(i)
                w = item.widget() if item else None
                if isinstance(w, MC):
                    src_mcs.append((w._label, w.pv, bool(getattr(w, "_custom_label", False))))
        # Fallback if no MCs found via the layout (e.g. nested):
        if not src_mcs:
            for mc in panel.findChildren(MC):
                src_mcs.append((mc._label, mc.pv, bool(getattr(mc, "_custom_label", False))))

        src_btns = [(cb.text(), cb.action_type, cb.action,
                     getattr(cb, '_bg', None), getattr(cb, '_fg', None),
                     getattr(cb, '_font_size', None))
                    for cb in list(panel.custom_buttons)]

        # Build the new panel — generate a key that doesn't collide with any
        # existing panel OR any key previously recorded in _deleted_panels
        # (those would be silently dropped by the loader).
        while True:
            self._next_panel_id += 1
            new_key = f"{base_title}#{self._next_panel_id}::{tab_name}"
            if new_key not in self._panels and new_key not in self._deleted_panels:
                break
        new_panel = Panel(base_title + " (copy)", new_key, canvas)

        lay = QtWidgets.QHBoxLayout(new_panel) if is_horizontal else QtWidgets.QVBoxLayout(new_panel)
        lay.setContentsMargins(6, 22, 6, 6)
        lay.setSpacing(3)

        for label, pv, custom in src_mcs:
            new_mc = MC(label, pv)
            new_mc._custom_label = custom
            lay.addWidget(new_mc)
            self.mcs.append(new_mc)
            if hasattr(self, '_pve'):
                self._pve.monitor_async(new_mc.get_pvs())

        for text, atype, aval, bg, fg, fs in src_btns:
            new_btn = CfgButton(text, atype, aval, bg, fg, fs, new_panel)
            lay.addWidget(new_btn)
            new_panel.custom_buttons.append(new_btn)

        lay.addStretch()

        # Place below the original if possible, otherwise offset diagonally
        new_x = geo.x() + 20
        new_y = geo.y() + geo.height() + 8
        new_panel.setGeometry(new_x, new_y, geo.width(), geo.height())
        new_panel.show()
        new_panel.set_edit(self._edit_mode)
        self._panels[new_key] = new_panel
        self._panel_tab_map[new_key] = tab_name

    # ── cross-layout clipboard (E7) ──────────────────────────────────
    _CLIPBOARD_PATH = os.path.expanduser("~/.bl_gui/clipboard.json")

    def _copy_panel_to_clipboard(self, panel_key: str):
        """Snapshot a panel to ~/.bl_gui/clipboard.json — a single-slot
        clipboard shared across bl_gui sessions and layouts. Paste
        rebuilds the panel via preset/plugin registry on any layout
        that recognises the base name."""
        snap = self._snapshot_panel(panel_key)
        if snap is None:
            self.statusBar().showMessage(
                f"Cannot copy {panel_key!r} — no such panel.", 3000)
            return
        try:
            os.makedirs(os.path.dirname(self._CLIPBOARD_PATH), exist_ok=True)
            tmp = self._CLIPBOARD_PATH + ".tmp"
            with open(tmp, "w") as fh:
                json.dump(snap, fh, indent=2)
                fh.flush(); os.fsync(fh.fileno())
            os.replace(tmp, self._CLIPBOARD_PATH)
        except Exception as e:  # noqa: BLE001
            self.statusBar().showMessage(
                f"Copy to clipboard failed: {e}", 5000)
            return
        self.statusBar().showMessage(
            f"Copied {snap.get('title') or panel_key!r} to clipboard.", 3000)
        print(f"[CLIPBOARD] wrote {self._CLIPBOARD_PATH}: {snap.get('base')!r}")

    def _paste_panel_from_clipboard(self):
        """Rebuild whatever's in ~/.bl_gui/clipboard.json onto the
        current tab. The clipboard survives relaunches so this works
        across layouts too — copy from bl32id, quit, launch MyGui,
        paste. New panel gets a fresh key if the original is taken."""
        try:
            with open(self._CLIPBOARD_PATH) as fh:
                snap = json.load(fh)
        except FileNotFoundError:
            self.statusBar().showMessage(
                "Clipboard is empty. Right-click a panel → Copy Panel first.",
                4000)
            return
        except Exception as e:  # noqa: BLE001
            self.statusBar().showMessage(
                f"Clipboard read failed: {e}", 5000)
            return
        # Retarget to current tab so paste always lands where the
        # user is looking.
        current_tab = self.tab_widget.tabText(self.tab_widget.currentIndex())
        if current_tab:
            snap["tab"] = current_tab
        # Offset the geometry a bit so the pasted panel doesn't stack
        # exactly on top of any existing one at the source coords.
        g = snap.get("geometry")
        if isinstance(g, list) and len(g) == 4:
            snap["geometry"] = [g[0] + 30, g[1] + 30, g[2], g[3]]
        new_key = self._restore_panel(snap)
        if new_key is None:
            self.statusBar().showMessage(
                f"Paste failed — base {snap.get('base')!r} has no "
                f"preset or plugin here.", 5000)
            return
        # Record undo — remove the pasted panel on undo, re-run the
        # restore on redo (from a fresh copy of snap so the second
        # paste isn't offset again).
        snap_for_redo = json.loads(json.dumps(snap))
        def _undo(k=new_key):
            if k in self._panels:
                self._remove_panel(k, record=False)
        def _redo(s=snap_for_redo):
            self._restore_panel(s)
        self._record_op(f"Paste panel {snap.get('title') or new_key!r}",
                        _undo, _redo)
        self.statusBar().showMessage(
            f"Pasted {snap.get('title') or new_key!r} onto {current_tab!r}.",
            3000)

    def _rekey_panel(self, old_key: str, new_key: str):
        """Rename a panel's key across every tracking dict so its
        saved geometry / buttons / mcs / pv_fields look up correctly.
        Used by the loader when a preset builder produces a base key
        (e.g. "Launchers::Expert Mode") but the saved layout used a
        duplicate suffix (e.g. "Launchers#7::Expert Mode")."""
        if old_key == new_key or old_key not in self._panels:
            return
        if new_key in self._panels:
            # Would clobber another panel — refuse.
            print(f"[REKEY] refusing to overwrite existing key {new_key!r}")
            return
        p = self._panels.pop(old_key)
        p.key = new_key
        self._panels[new_key] = p
        tab = self._panel_tab_map.pop(old_key, None)
        if tab is not None:
            self._panel_tab_map[new_key] = tab
        # Every other per-panel-key dict, so custom rows, PV overrides,
        # "emptied on purpose" markers and button deletions follow the
        # panel instead of being saved under a key that no longer exists.
        for name in ("_pv_fields", "_plugin_widgets", "_custom_rows",
                     "_deleted_buttons"):
            d = getattr(self, name, None)
            if d is not None and old_key in d:
                d[new_key] = d.pop(old_key)
        if old_key in self._mc_touched:
            self._mc_touched.discard(old_key)
            self._mc_touched.add(new_key)
        if getattr(self, "_selected_panel_key", None) == old_key:
            self._selected_panel_key = new_key

    def _snapshot_panel(self, panel_key: str):
        """Capture the full state of a panel so it can be recreated
        later by _restore_panel. Returns None if the panel doesn't
        exist. Shape mirrors what _save_layout writes so a snapshot
        is self-contained and JSON-serializable (used by E7 clipboard
        and E3 delete-undo)."""
        p = self._panels.get(panel_key)
        if p is None:
            return None
        tab = self._panel_tab_map.get(panel_key, "")
        base = panel_key.split("::")[0].split("#")[0]
        g = p.geometry()
        snap = {
            "key": panel_key,
            "tab": tab,
            "base": base,
            "geometry": [g.x(), g.y(), g.width(), g.height()],
            "title": p.title_text(),
        }
        import re as _re
        tm = _re.search(r'(\d+)\s*pt', p._title.styleSheet())
        if tm:
            snap["title_font"] = int(tm.group(1))
        pw = getattr(self, "_plugin_widgets", {})
        if panel_key in pw:
            snap["plugin_kind"] = pw[panel_key]
        if p.custom_buttons:
            snap["buttons"] = [b.to_dict() for b in p.custom_buttons]
        panel_mcs = p.findChildren(MC)
        if panel_mcs:
            snap["mcs"] = [
                {"label": mc._label, "pv": mc.pv,
                 "custom": bool(mc._custom_label), "twv": mc.twv.text()}
                for mc in panel_mcs
            ]
        slot = self._pv_fields.get(panel_key, {})
        if slot:
            out = {}
            for fid, f in slot.items():
                d = f.get_pvs_dict() if hasattr(f, "get_pvs_dict") else None
                out[fid] = d if d is not None else getattr(f, "pv", "")
            snap["pv_fields"] = out
        rows = self._custom_rows.get(panel_key)
        if rows:
            snap["custom_rows"] = json.loads(json.dumps(rows))
        spec = _tables.table_spec(p)
        if spec:
            snap["table"] = spec
        return snap

    def _restore_panel(self, snapshot: dict):
        """Recreate a panel from a snapshot. Returns the resulting
        panel key (may differ from snapshot['key'] if the target key
        was reused since delete). Rebuilds via the preset registry
        or the plugin registry, then re-applies geometry, title,
        title font, custom buttons, motor cards, and PV field
        overrides. Shared by E3 (delete undo) and E7 (paste)."""
        tab = snapshot.get("tab") or ""
        base = snapshot.get("base") or ""
        if not tab or not base:
            return None
        for i in range(self.tab_widget.count()):
            if self.tab_widget.tabText(i) == tab:
                self.tab_widget.setCurrentIndex(i); break
        plugin_kind = snapshot.get("plugin_kind")
        before_keys = set(self._panels.keys())
        if plugin_kind:
            self._add_widget_from_registry(plugin_kind, panel_name=base)
        else:
            preset_entry = _wreg.preset_for_base(base)
            if preset_entry is None:
                canvas = self._tab_canvases.get(tab)
                if canvas is None:
                    return None
                new_p = Panel(base, self._unique_key(base, tab), canvas)
                # A bare panel needs a layout, or restored motor cards
                # end up parentless (never shown, still updated).
                _bl = QtWidgets.QHBoxLayout(new_p) if snapshot.get("mcs") \
                    else QtWidgets.QVBoxLayout(new_p)
                _bl.setContentsMargins(6, 22, 6, 6); _bl.setSpacing(3)
                if self.isVisible():
                    new_p.show()  # runtime restore — safe to show now
                self._panels[new_p.key] = new_p
                self._panel_tab_map[new_p.key] = tab
            else:
                self._build_state = {'x': 50, 'y': 50, 'GAP': 4,
                                     'iy': 50, 'ci': 0}
                _def, _w, _h, builder = preset_entry
                try:
                    builder(self, tab)
                except Exception as e:  # noqa: BLE001
                    print(f"[RESTORE] preset build failed for {base!r}: {e}")
                    return None
        new_keys = [k for k in self._panels if k not in before_keys]
        if not new_keys:
            return None
        # A preset builder may create several panels; the one we want
        # is the panel whose base name matches the snapshot.
        same_base = [k for k in new_keys
                     if k.split("::")[0].split("#")[0] == base]
        new_key = (same_base or new_keys)[0]
        if new_key in self._deleted_panels:
            self._deleted_panels.remove(new_key)
        p = self._panels[new_key]
        g = snapshot.get("geometry")
        if isinstance(g, list) and len(g) == 4:
            p.setGeometry(*g)
        title = snapshot.get("title")
        if isinstance(title, str) and title:
            p._title.setText(title)
            p._title.adjustSize()
        tf = snapshot.get("title_font")
        if isinstance(tf, int):
            p._title.setStyleSheet(
                f"color: #73dfff; font-weight:bold;font-size:{tf}pt; "
                f"background: transparent; padding: 2px 6px;")
            p._title.adjustSize()
        btn_list = snapshot.get("buttons")
        if btn_list:
            for existing in list(p.custom_buttons):
                lay = p.layout()
                if lay is not None:
                    lay.removeWidget(existing)
                existing.setParent(None); existing.deleteLater()
            p.custom_buttons.clear()
            cols = getattr(p, "_grid_cols", None)
            for idx, bd in enumerate(btn_list):
                btn = CfgButton.from_dict(bd, p)
                btn.setMinimumHeight(34)
                lay = p.layout()
                if isinstance(lay, QtWidgets.QGridLayout) and cols:
                    lay.addWidget(btn, idx // cols, idx % cols)
                elif lay is not None:
                    lay.addWidget(btn)
                p.custom_buttons.append(btn)
        mc_data = snapshot.get("mcs")
        if mc_data:
            for existing_mc in p.findChildren(MC):
                self.mcs = [m for m in self.mcs if m is not existing_mc]
                existing_mc.setParent(None); existing_mc.deleteLater()
            lay = p.layout()
            for md in mc_data:
                mc = MC(md.get("label", ""), md.get("pv", ""))
                mc._custom_label = bool(md.get("custom"))
                if md.get("twv"):
                    mc.twv.setText(md["twv"])
                if lay is not None:
                    lay.addWidget(mc)
                self.mcs.append(mc)
        pv_data = snapshot.get("pv_fields", {})
        slot = self._pv_fields.setdefault(new_key, {})
        for fid, saved in pv_data.items():
            f = slot.get(fid)
            if f is None:
                continue
            try:
                self._apply_saved_pv(f, saved)
            except Exception as ex:  # noqa: BLE001
                print(f"[RESTORE] PV field {fid}: {ex}")
        for cfg in snapshot.get("custom_rows") or []:
            try:
                self._add_custom_pv_row(p, cfg, record=True)
            except Exception as e:  # noqa: BLE001
                print(f"[RESTORE] custom row {cfg.get('field_id')!r} failed: {e}")
        if plugin_kind:
            if not hasattr(self, "_plugin_widgets"):
                self._plugin_widgets = {}
            self._plugin_widgets[new_key] = plugin_kind
        if snapshot.get("table"):
            _tables.apply_spec(p, snapshot["table"])
        # Subscribe the restored panel's PVs — _start_monitors only ran
        # once at startup, so without this a pasted / undo-restored
        # panel would show no live values.
        pve = getattr(self, "_pve", None)
        if pve is not None:
            pvs = []
            for mc in p.findChildren(MC):
                pvs.extend(mc.get_pvs())
            for f in self._pv_fields.get(new_key, {}).values():
                if hasattr(f, "monitored_pvs"):
                    pvs.extend(f.monitored_pvs())
            pve.monitor_async(pvs)
        p.set_edit(self._edit_mode)
        return new_key

    @staticmethod
    def _apply_saved_pv(f, saved):
        """Apply one saved "_pv_fields" entry to its widget. A plain string
        on a ValveField / ToggleField (whose .pv is a read-only alias of
        status_pv) sets the status PV; it used to raise and abort the rest
        of the layout load (e.g. bl2bm's Use Calibration / shaker run)."""
        if isinstance(saved, str):
            if hasattr(f, "status_pv"):
                f.status_pv = saved.strip()
            elif hasattr(f, "pv"):
                f.pv = saved.strip()
        elif isinstance(saved, dict) and hasattr(f, "set_pvs_dict"):
            f.set_pvs_dict(saved)

    def _remove_panel(self, panel_key, record=True):
        """Remove a panel and clean up references."""
        # Snapshot before deletion so undo can rebuild the panel with
        # its title, geometry, buttons, motor cards and PV wiring
        # intact. Only records when it's a user-facing deletion — the
        # loader calls _remove_panel with record=False for cleanup of
        # hidden panels at startup, and those shouldn't clutter the
        # history.
        if record and not getattr(self, "_undo_in_progress", False):
            snap = self._snapshot_panel(panel_key)
            if snap is not None:
                def _undo(s=snap):
                    self._restore_panel(s)
                def _redo(k=panel_key):
                    self._remove_panel(k, record=False)
                self._record_op(
                    f"Delete panel {snap.get('title') or panel_key!r}",
                    _undo, _redo)
        if record and panel_key not in self._deleted_panels:
            self._deleted_panels.append(panel_key)
        # Clear selection if the deleted panel was selected.
        if getattr(self, "_selected_panel_key", None) == panel_key:
            self._selected_panel_key = None
            insp = getattr(self, "_inspector", None)
            if insp is not None:
                insp.show_panel(None)
        panel = self._panels.pop(panel_key, None)
        self._panel_tab_map.pop(panel_key, None)
        if panel:
            # Remove motor cards that belong to this panel
            panel_mcs = panel.findChildren(MC)
            self.mcs = [m for m in self.mcs if m not in panel_mcs]
            # Remove PVField / ValveField registrations for this panel
            self._pv_fields.pop(panel_key, None)
            # Drop per-panel persistence so a deleted panel's custom rows
            # / plugin kind aren't written back as orphans on save (the
            # undo snapshot above carries them for restore).
            self._custom_rows.pop(panel_key, None)
            getattr(self, "_plugin_widgets", {}).pop(panel_key, None)
            getattr(self, "_deleted_buttons", {}).pop(panel_key, None)
            self._mc_touched.discard(panel_key)
            # Drop any In/Out row-label references that live inside this panel;
            # otherwise the C++ QLabels get destroyed with the panel while
            # self._io_labels keeps dangling PyQt wrappers, and the next
            # _save_layout crashes reading .text() on them.
            io_labels = getattr(self, "_io_labels", None)
            if io_labels:
                panel_labels = set(panel.findChildren(QtWidgets.QLabel))
                for fid in list(io_labels.keys()):
                    kept = [w for w in io_labels[fid] if w not in panel_labels]
                    if kept:
                        io_labels[fid] = kept
                    else:
                        del io_labels[fid]
            panel.deleteLater()
        # Refresh outliner if edit mode is active.
        if getattr(self, "_edit_mode", False):
            self._refresh_outliner()

    # ── tab operations ───────────────────────────────────────────────

    def _on_tab_changed(self, idx):
        """Resize window and hide edit controls based on tab."""
        if idx < 0: return
        # Save outgoing tab's window size
        if hasattr(self, '_current_tab'):
            prev = self._current_tab
            if prev and self.isVisible() and not (
                    self.isMaximized() or self.isFullScreen()):
                self._tab_sizes[prev] = (self.width(), self.height())
        tab_name = self.tab_widget.tabText(idx)
        self._current_tab = tab_name
        # Apply window size for this tab
        size = self._tab_sizes.get(tab_name)
        # No showNormal(): during __init__ (first addTab fires this) it
        # showed the window before the panel hierarchy existed, and at
        # runtime it un-maximized the user's window on every tab switch.
        if size and not (self.isMaximized() or self.isFullScreen()):
            self.resize(size[0], size[1])
        # Edit controls only visible in edit-allowed mode on non-User tabs
        if self._allow_edit:
            # Editor controls only while edit mode is on (matches
            # _toggle_edit); the 32-ID "User Mode" tab additionally hides
            # them.
            show = bool(getattr(self, "_edit_mode", False)) \
                and tab_name != "User Mode"
            self.font_slider.setVisible(show)
            self.font_lbl.setVisible(show)
            self._font_label_widget.setVisible(show)
            self.add_panel_btn.setVisible(show)
            self.add_tab_btn.setVisible(show)
            self.add_widget_btn.setVisible(show)

    def _tab_context_menu(self, pos):
        if not self._allow_edit or not self._edit_mode: return
        idx = self.tab_widget.tabBar().tabAt(pos)
        if idx < 0: return
        tab_name = self.tab_widget.tabText(idx)
        menu = QtWidgets.QMenu(self)
        menu.setStyleSheet("QMenu{background:#2d2d2d;color:#e0e0e0;} QMenu::item:selected{background:#1e5a8e;}")
        menu.addAction("Rename Tab...", lambda: self._rename_tab(idx))
        menu.addAction("Tab Label Size...", self._set_tab_label_size)
        menu.addAction("Delete Tab...", lambda: self._delete_tab(idx))
        menu.addSeparator()
        menu.addAction("Restore All Default Panels...", lambda: self._restore_default_panels(tab_name))
        menu.exec_(self.tab_widget.tabBar().mapToGlobal(pos))

    def _restore_default_panels(self, tab_name):
        """Destroy all panels on this tab and rebuild the defaults.
        Warning: custom buttons and position edits on this tab are lost."""
        reply = QtWidgets.QMessageBox.warning(
            self, "Restore Default Panels",
            f"This will delete ALL panels on tab '{tab_name}' and rebuild the defaults.\n\n"
            "Custom buttons and position/size edits on this tab will be LOST.\n\n"
            "Continue?",
            QtWidgets.QMessageBox.Yes | QtWidgets.QMessageBox.No,
            QtWidgets.QMessageBox.No,
        )
        if reply != QtWidgets.QMessageBox.Yes:
            return
        # Remove all panels on this tab without recording them as "deleted"
        for key in [k for k, t in self._panel_tab_map.items() if t == tab_name]:
            self._remove_panel(key, record=False)
        # Clear deleted record for this tab
        self._deleted_panels = [k for k in self._deleted_panels
                                if not k.endswith(f"::{tab_name}")]
        self._build_all_panels(tab_name)
        for key, p in self._panels.items():
            if self._panel_tab_map.get(key) == tab_name:
                p.set_edit(self._edit_mode)

    def _set_tab_label_size(self):
        """Let the user set the tab label font size and padding."""
        cur_fs = self._tab_label_font_size
        val, ok = QtWidgets.QInputDialog.getInt(
            self, "Tab Label Size", "Font size (pt):", cur_fs, 8, 30)
        if ok:
            self._tab_label_font_size = val
            self._apply_tab_label_style()

    def _apply_tab_label_style(self):
        """Apply current tab label font size to the tab bar via stylesheet."""
        fs = self._tab_label_font_size
        pad_v = max(4, fs // 2)
        pad_h = max(8, fs)
        self.tab_widget.tabBar().setStyleSheet(
            f"QTabBar::tab{{background:#2d2d2d;color:#e0e0e0;"
            f"padding:{pad_v}px {pad_h}px;border:1px solid #404040;"
            f"border-bottom:none;margin-right:2px;font-weight:bold;font-size:{fs}pt;}}"
            f"QTabBar::tab:selected{{background:#1e5a8e;color:#fff;}}"
            f"QTabBar::tab:hover{{background:#3a3a3a;}}")

    def _set_tab_size(self, tab_name):
        cur = self._tab_sizes.get(tab_name, (1780, 900))
        dlg = QtWidgets.QDialog(self); dlg.setWindowTitle(f"Canvas Size for '{tab_name}'")
        dlg.setStyleSheet("QDialog{background:#000;color:#e0e0e0;}"
            "QLabel{color:#e0e0e0;} QSpinBox{background:#2d2d2d;color:#e0e0e0;padding:4px;border:1px solid #404040;border-radius:3px;}"
            "QPushButton{background:#2d2d2d;color:#e0e0e0;padding:6px 12px;border:1px solid #404040;border-radius:3px;}")
        fl = QtWidgets.QFormLayout(dlg); fl.setSpacing(8)
        w_spin = QtWidgets.QSpinBox(); w_spin.setRange(400, 6000); w_spin.setValue(cur[0]); w_spin.setSuffix(" px")
        h_spin = QtWidgets.QSpinBox(); h_spin.setRange(300, 4000); h_spin.setValue(cur[1]); h_spin.setSuffix(" px")
        fl.addRow("Width:", w_spin); fl.addRow("Height:", h_spin)
        hint = QtWidgets.QLabel("Sets the scrollable canvas area.\nSmaller = no scrollbar needed if panels fit.")
        hint.setStyleSheet("color:#888;font-size:8pt;"); fl.addRow(hint)
        btns = QtWidgets.QHBoxLayout()
        bok = QtWidgets.QPushButton("OK"); bok.setStyleSheet("background:#1e5a8e;color:#fff;font-weight:bold;font-size:9pt;")
        bok.clicked.connect(dlg.accept); btns.addWidget(bok)
        bc = QtWidgets.QPushButton("Cancel"); bc.clicked.connect(dlg.reject); btns.addWidget(bc)
        fl.addRow(btns)
        if dlg.exec_() == QtWidgets.QDialog.Accepted:
            self._tab_sizes[tab_name] = (w_spin.value(), h_spin.value())

    def _rename_tab(self, idx):
        old_name = self.tab_widget.tabText(idx)
        text, ok = QtWidgets.QInputDialog.getText(self, "Rename Tab", "New name:", text=old_name)
        if not ok or not text or text == old_name: return
        if text in self._tab_canvases:
            QtWidgets.QMessageBox.warning(self, "Exists", f"Tab '{text}' already exists."); return
        canvas = self._tab_canvases.pop(old_name); self._tab_canvases[text] = canvas
        # Carry over tab size
        if old_name in self._tab_sizes:
            self._tab_sizes[text] = self._tab_sizes.pop(old_name)
        # Update panel keys and tab map
        for old_key in list(self._panels.keys()):
            if self._panel_tab_map.get(old_key) == old_name:
                base = old_key.rsplit("::", 1)[0]
                new_key = f"{base}::{text}"
                self._rekey_panel(old_key, new_key)
                self._panel_tab_map[new_key] = text
        self.tab_widget.setTabText(idx, text)

    def _delete_tab(self, idx):
        tab_name = self.tab_widget.tabText(idx)
        panels_in_tab = [k for k, v in self._panel_tab_map.items() if v == tab_name]
        other_tabs = [n for n in self._tab_names() if n != tab_name]
        if not other_tabs:
            QtWidgets.QMessageBox.warning(self, "Cannot Delete", "Cannot delete the last tab."); return
        if panels_in_tab:
            reply = QtWidgets.QMessageBox.question(self, "Delete Tab",
                f"Tab '{tab_name}' has {len(panels_in_tab)} panel(s).\nThey will be moved to '{other_tabs[0]}'. Continue?",
                QtWidgets.QMessageBox.Yes | QtWidgets.QMessageBox.No)
            if reply != QtWidgets.QMessageBox.Yes: return
            for pk in panels_in_tab:
                self._move_panel_to_tab(pk, other_tabs[0])
        self._tab_canvases.pop(tab_name, None)
        self._tab_sizes.pop(tab_name, None)
        page = self.tab_widget.widget(idx)
        self.tab_widget.removeTab(idx)
        if page is not None:
            page.deleteLater()

    def _add_new_tab(self):
        text, ok = QtWidgets.QInputDialog.getText(self, "New Tab", "Tab name:")
        if not ok or not text: return
        if text in self._tab_canvases:
            QtWidgets.QMessageBox.warning(self, "Exists", f"Tab '{text}' already exists."); return
        self._create_tab(text)

    def _add_new_panel(self):
        text, ok = QtWidgets.QInputDialog.getText(self, "New Panel", "Panel name:")
        if not ok or not text: return
        current_tab = self.tab_widget.tabText(self.tab_widget.currentIndex())
        p, _ = self._make_panel(text, 200, 100, current_tab)
        p.setGeometry(50, 50, 200, 100); p.set_edit(True)
        lay = QtWidgets.QVBoxLayout(); lay.setContentsMargins(6, 22, 6, 6); lay.addStretch(); p.setLayout(lay)

    def _widget_registry(self):
        """Registry of plugin widgets available under the + Widget menu.
        Each entry: menu_label → (default_panel_name, default_w,
        default_h, factory(parent) → QWidget). Factories receive the
        containing Panel; they can read `parent.key` if they need
        per-instance persistence keyed by panel. Add a new entry by
        appending one line here; nothing else in main_window needs to
        change. Post-creation, _add_widget_from_registry inspects the
        widget's type and hooks it into the correct subscription list
        (self.mcs for MCs, self._pv_fields for PVField/ValveField)."""
        def _webview_factory(parent):
            from .beamlines.bl32id.camera_view import CameraView
            return CameraView(panel_key=getattr(parent, "key", None),
                              parent=parent)

        def _mctoptics_factory(parent):
            from .beamlines.bl32id.mctoptics_view import MCTOpticsView
            return MCTOpticsView(parent=parent)

        def _motor_factory(parent):
            return MC("New Motor", "")

        def _valve_factory(parent):
            from .pv_field import ValveField
            fid = self._new_field_id("valve")
            return ValveField(status_pv="", on_pv="", off_pv="",
                              field_id=fid,
                              label_text="New Valve",
                              on_text="On", off_text="Off",
                              parent=parent)

        def _toggle_factory(parent):
            from .pv_field import ToggleField
            fid = self._new_field_id("toggle")
            return ToggleField(status_pv="", open_pv="", close_pv="",
                               field_id=fid,
                               label_text="Toggle",
                               parent=parent)

        def _sp_factory(parent):
            from .pv_field import PVField
            return PVField('sp', "", field_id=self._new_field_id("sp"),
                           placeholder="setpoint", parent=parent)

        def _wf_factory(parent):
            from .pv_field import PVField
            return PVField('wf', "", field_id=self._new_field_id("wf"),
                           placeholder="long text", parent=parent)

        def _rb_factory(parent):
            from .pv_field import PVField
            return PVField('rb', "", field_id=self._new_field_id("rb"),
                           parent=parent)

        def _led_factory(parent):
            from .pv_field import PVField
            return PVField('led', "", field_id=self._new_field_id("led"),
                           parent=parent)

        def _btn_factory(parent):
            from .pv_field import PVField
            return PVField('btn', "", field_id=self._new_field_id("btn"),
                           button_text="Action", button_value=1,
                           parent=parent)

        builtin = {
            "Motor card":         ("Motor", 130, 200, _motor_factory),
            "Valve / Shutter":    ("Valve", 260, 90,  _valve_factory),
            "Toggle button":      ("Toggle", 180, 90, _toggle_factory),
            "Setpoint field (SP)": ("Setpoint", 240, 60, _sp_factory),
            "Long text field (waveform)": ("Text", 360, 60, _wf_factory),
            "Readback field (RB)": ("Readback", 240, 60, _rb_factory),
            "LED indicator":      ("LED",   140, 60,  _led_factory),
            "Action button":      ("Action", 180, 60, _btn_factory),
            "Web view / Camera":  ("Web view", 480, 360, _webview_factory),
            "MCT Optics":         ("MCTOptics", 520, 420, _mctoptics_factory),
        }
        # Merge in atomic widgets registered from widgets_ext modules
        # or ~/.bl_gui/widgets/. Built-ins listed first (menu order);
        # extension entries appended after unless they collide (in
        # which case the extension wins — lets a project override a
        # built-in with a locally-patched version).
        merged = dict(builtin)
        for label, entry in _wreg.registered_widgets().items():
            merged[label] = entry
        return merged

    def _populate_widget_registry(self):
        """Ensure widgets_ext modules are imported (register-on-import)
        AND that every PANEL_PRESETS entry is registered as a preset
        with a bound-method builder. Idempotent — the underlying
        registry replaces on same key, and discovery uses importlib
        which no-ops on re-import."""
        if not getattr(self, "_widgets_discovered", False):
            _wreg.discover_all()
            self._widgets_discovered = True
        # Bind each Win._build_panel_* method as a preset builder so
        # the + Widget menu (and the load path in Phase 3) can find
        # them via the same API third-party widgets use.
        #
        # Motor panels are not presets: their motors come only from the
        # layout's saved "_mcs" (no built-in beamline motor lists).
        _seen_methods = set()
        # Friendlier label for method names that map from multiple
        # panel base titles — used only in the menu; the underlying
        # default_name (needed for load-path name-matching later)
        # keeps the first base title seen.
        _label_overrides = {
            "_build_panel_beam_info":    "Machine info",
            "_build_panel_beam_status":  "Beam status",
            "_build_panel_ops_messages": "OPS messages",
            "_build_panel_pv_save_load": "PV save / load",
            "_build_panel_plc_outputs":  "PLC outputs",
            "_build_panel_bpm_epid":     "BPM / EPID",
            "_build_panel_all_stop":     "ALL STOP",
            "_build_panel_in_out":       "In / Out",
        }
        for base_name, (method_name, w, h) in self.PANEL_PRESETS.items():
            if method_name in _seen_methods:
                continue
            _seen_methods.add(method_name)
            method = getattr(self, method_name, None)
            if method is None:
                continue
            label = _label_overrides.get(method_name, base_name)
            # default-arg closure so the loop var doesn't leak.
            def _builder(win, tab_name, _m=method):
                return _m(tab_name)
            _wreg.register_preset(label, base_name, w, h, _builder)

    def _add_preset_from_registry(self, label):
        """Handler for + Widget → Presets ▸ <label>. Primes the
        _build_state shared-var dict so the preset builder (which
        was originally an inline section of _build_all_panels) has
        the (x, y, GAP, iy, ci) locals it expects, then invokes the
        builder for the currently-shown tab."""
        entry = _wreg.registered_presets().get(label)
        if entry is None:
            print(f"[WIDGETS] unknown preset {label!r}")
            return
        default_name, w, h, builder = entry
        current_tab = self.tab_widget.tabText(self.tab_widget.currentIndex())
        if not current_tab:
            print("[WIDGETS] no current tab, cannot drop preset")
            return
        # Reset the shared-state dict so builders that read x/y see a
        # sensible starting position (top-left of the canvas). Users
        # can drag / resize after the drop.
        self._build_state = {'x': 50, 'y': 50, 'GAP': 4, 'iy': 50, 'ci': 0}
        before_keys = set(self._panels.keys())
        try:
            builder(self, current_tab)
        except Exception as e:  # noqa: BLE001
            print(f"[WIDGETS] preset {label!r} failed to build: {e}")
            import traceback
            traceback.print_exc()
            return
        # If the builder marked a panel as pre-deleted (via the opt-in
        # keep_keys mechanism) it would silently return None-panel and
        # not add anything. Detect and log so the user isn't left
        # wondering.
        added = [k for k in self._panels if k not in before_keys]
        if not added:
            print(f"[WIDGETS] preset {label!r} produced no visible panel")
            return
        # Match edit-mode state and force widget refresh so the newly
        # added panel is immediately draggable.
        for k in added:
            self._panels[k].set_edit(self._edit_mode)
        print(f"[WIDGETS] preset {label!r} added: {added}")
        # Record undo op: capture the snapshot of what was just added
        # so redo can rebuild identically. Undo simply deletes them.
        if not getattr(self, "_undo_in_progress", False):
            snaps = [self._snapshot_panel(k) for k in added]
            snaps = [s for s in snaps if s is not None]
            def _undo(ks=list(added)):
                for k in ks:
                    if k in self._panels:
                        self._remove_panel(k, record=False)
            def _redo(ss=snaps):
                for s in ss:
                    self._restore_panel(s)
            self._record_op(f"Add preset {label!r}", _undo, _redo)
        # Refresh outliner in edit mode.
        if getattr(self, "_edit_mode", False):
            self._refresh_outliner()

    def _new_field_id(self, prefix: str) -> str:
        """Generate a unique field_id for a dynamically-added PV field.
        Increments a per-session counter so multiple widgets of the
        same kind don't collide."""
        counter = getattr(self, "_field_id_counter", 0) + 1
        self._field_id_counter = counter
        return f"{prefix}_{counter}"

    def _add_widget_from_registry(self, key, panel_name=None):
        """Create a new panel on the current tab and drop the widget
        produced by the registry entry `key` inside it. Panel geometry
        starts at (50, 50) at the widget's default size; user can move
        and resize in edit mode from there. When called from
        _load_layout, `panel_name` is the saved panel base name so the
        recreated panel key matches the saved geometry entry."""
        entry = self._widget_registry().get(key)
        if entry is None:
            return
        default_name, w, h, factory = entry
        if panel_name is not None:
            default_name = panel_name
        # Give each new panel a unique name so a saved layout can carry
        # multiple instances (Camera 1, Camera 2, …).
        base = default_name
        existing = {k.split("::", 1)[0] for k in self._panels}
        name = base
        n = 2
        while name in existing:
            name = f"{base} {n}"; n += 1
        current_tab = self.tab_widget.tabText(self.tab_widget.currentIndex())
        p, _ = self._make_panel(name, w, h, current_tab)
        p.setGeometry(50, 50, w, h)
        # Small safety floor only — the widget inside has its own
        # minimum (MC = 100x140, PV fields ~ their content), so the
        # panel's layout keeps it visible without us hard-coding 240x140
        # here. This lets the user shrink the panel down to the widget's
        # own natural minimum in edit mode.
        p.setMinimumSize(80, 40)
        # Match whatever edit-mode state the window is currently in.
        # Hardcoding True made the panel draggable in normal mode when
        # _load_layout invoked us on startup.
        p.set_edit(getattr(self, "_edit_mode", False))
        lay = QtWidgets.QVBoxLayout()
        lay.setContentsMargins(6, 22, 6, 6)
        widget = factory(p)
        lay.addWidget(widget)
        p.setLayout(lay)
        # Type-specific registration so the PV engine / save-load
        # infrastructure treats the widget the same as one built by
        # _build_all_panels.
        from .pv_field import PVField, ValveField, ToggleField
        pv_names_new = []
        if isinstance(widget, MC):
            self.mcs.append(widget)
            pv_names_new.extend(widget.get_pvs())
        elif isinstance(widget, (PVField, ValveField, ToggleField)):
            slot = self._pv_fields.setdefault(p.key, {})
            slot[widget.field_id] = widget
            pv_names_new.extend(getattr(widget, "monitored_pvs",
                                        lambda: [])() or [])
        else:
            # Composite widget (e.g. MCTOpticsView): walk its descendants
            # and register every PVField / ValveField / ToggleField / MC
            # inside so PV updates and save/load work without each plugin
            # having to re-wire the engine itself.
            slot = self._pv_fields.setdefault(p.key, {})
            for child in widget.findChildren((PVField, ValveField, ToggleField)):
                fid = getattr(child, "field_id", None)
                if not fid:
                    continue
                slot[fid] = child
                pv_names_new.extend(
                    getattr(child, "monitored_pvs", lambda: [])() or [])
            for child in widget.findChildren(MC):
                self.mcs.append(child)
                pv_names_new.extend(child.get_pvs())
        # If the engine is already running, subscribe to the new PVs
        # so the widget starts receiving updates immediately (rather
        # than waiting for the next full restart).
        pve = getattr(self, "_pve", None)
        if pve is not None and pv_names_new:
            import threading
            threading.Thread(target=pve.monitor_many,
                             args=([p for p in pv_names_new if p],),
                             daemon=True,
                             name=f"pv-monitor-new-{p.key}").start()

        # Explicitly show the widget in case something in the panel's
        # edit-mode toggle above suppressed it. But only if Win is
        # already visible — during __init__/load, showing a panel
        # over X11/NoMachine promotes it to a top-level X window
        # briefly. _show_all_panels() shows deferred panels once
        # Win itself becomes visible.
        if self.isVisible():
            widget.show()
            p.show()
        # Track so _save_layout can persist the widget-kind, and
        # _load_layout can rebuild it via _add_widget_from_registry.
        if not hasattr(self, "_plugin_widgets"):
            self._plugin_widgets = {}
        self._plugin_widgets[p.key] = key
        # If this panel key was previously marked deleted, un-delete it —
        # the user re-added it, so on next load it must NOT be skipped.
        # Fixes the "widget vanishes on restart even though it saved
        # fine" bug where a stale _deleted_panels entry silently
        # suppressed the re-added widget.
        if p.key in self._deleted_panels:
            self._deleted_panels.remove(p.key)
            print(f"[WIDGET] '{p.key}' removed from _deleted_panels")
        print(f"[WIDGET] added '{name}' ({w}x{h}) on tab {current_tab!r}; "
              f"panel geometry now {p.geometry().width()}x{p.geometry().height()}")
        # Record undo for atomic-widget add too. Skipped when this
        # call originates from the load path or a paste (both set
        # _undo_in_progress) so the history isn't polluted.
        if panel_name is None and not getattr(self, "_undo_in_progress", False):
            snap = self._snapshot_panel(p.key)
            if snap is not None:
                key_captured = p.key
                def _undo(k=key_captured):
                    if k in self._panels:
                        self._remove_panel(k, record=False)
                def _redo(s=snap):
                    self._restore_panel(s)
                self._record_op(f"Add widget {key!r}", _undo, _redo)
        # Refresh outliner in edit mode.
        if getattr(self, "_edit_mode", False):
            self._refresh_outliner()

    # ── font scale ───────────────────────────────────────────────────

    def _change_font_scale(self, pct):
        set_font_scale(pct)
        self.font_lbl.setText(f"{pct}%")
        for mc in self.mcs: mc.scale_fonts()

    def _apply_font_scale(self, category: str, new_val: float,
                           skip_apply: bool = False):
        """Update one category's font scale and rewrite every matching
        widget's stylesheet by the delta from the previous value. Using
        a delta (new / prev) instead of an absolute factor lets us play
        nicely with per-panel title-font tweaks (Panel right-click →
        Panel Title Font) — those changes stick because we scale from
        the current stylesheet each time rather than from a stale
        snapshot. ``skip_apply=True`` just stores the value without
        walking the tree (used during load to batch changes)."""
        if category not in FONT_CATEGORIES:
            return
        prev = self._font_scales.get(category, 1.0)
        if prev <= 0:
            prev = 1.0
        self._font_scales[category] = new_val
        if skip_apply or abs(new_val - prev) < 1e-6:
            return
        factor = new_val / prev
        for w in self.findChildren(QtWidgets.QWidget):
            if _inside_mc(w):
                continue
            if _widget_category(w) != category:
                continue
            ss = w.styleSheet()
            if not ss:
                continue
            w.setStyleSheet(_rescale_stylesheet(ss, factor))

    def _apply_all_font_scales_from_current(self):
        """After load, walk once with the accumulated saved scales
        applied as one factor per category. Assumes widgets start at
        their base (1.0) pt sizes."""
        for cat, val in self._font_scales.items():
            if abs(val - 1.0) < 1e-6:
                continue
            factor = val
            for w in self.findChildren(QtWidgets.QWidget):
                if _inside_mc(w):
                    continue
                if _widget_category(w) != cat:
                    continue
                ss = w.styleSheet()
                if not ss:
                    continue
                w.setStyleSheet(_rescale_stylesheet(ss, factor))

    def _open_fonts_dialog(self):
        """Modeless dialog with one slider per font category. Each
        slider fires _apply_font_scale live as you drag so the effect
        is visible immediately."""
        dlg = QtWidgets.QDialog(self)
        dlg.setWindowTitle("Font Sizes")
        dlg.setStyleSheet(
            "QDialog{background:#1c1c1c;color:#e0e0e0;}"
            "QLabel{color:#e0e0e0;font-size:9pt;}"
            "QPushButton{background:#2d2d2d;color:#e0e0e0;font-size:9pt;"
            "border:1px solid #404040;border-radius:3px;padding:4px 10px;}"
            "QPushButton:hover{background:#3a3a3a;}")
        grid = QtWidgets.QGridLayout(dlg)
        grid.setContentsMargins(12, 12, 12, 12); grid.setHorizontalSpacing(8)

        titles = {"titles": "Panel titles", "labels": "Row labels",
                  "values": "Readbacks / setpoints", "buttons": "Buttons"}
        for row, cat in enumerate(FONT_CATEGORIES):
            grid.addWidget(QtWidgets.QLabel(titles[cat]), row, 0)
            sl = QtWidgets.QSlider(QtCore.Qt.Horizontal)
            sl.setRange(50, 250)
            sl.setValue(int(round(self._font_scales.get(cat, 1.0) * 100)))
            sl.setFixedWidth(200)
            sl.setStyleSheet(
                "QSlider::groove:horizontal{border:1px solid #404040;"
                "height:6px;background:#2d2d2d;border-radius:3px;}"
                "QSlider::handle:horizontal{background:#2980b9;"
                "border:1px solid #3a95d8;width:14px;margin:-5px 0;"
                "border-radius:7px;}"
                "QSlider::handle:horizontal:hover{background:#3a95d8;}")
            val_lbl = QtWidgets.QLabel(f"{sl.value()}%")
            val_lbl.setFixedWidth(45)
            grid.addWidget(sl, row, 1)
            grid.addWidget(val_lbl, row, 2)

            def _on_change(v, c=cat, lbl=val_lbl):
                lbl.setText(f"{v}%")
                self._apply_font_scale(c, v / 100.0)
            sl.valueChanged.connect(_on_change)

        # Reset row
        reset_btn = QtWidgets.QPushButton("Reset all to 100%")
        def _reset_all():
            for r, cat in enumerate(FONT_CATEGORIES):
                sl_w = grid.itemAtPosition(r, 1).widget()
                sl_w.setValue(100)
        reset_btn.clicked.connect(_reset_all)
        close_btn = QtWidgets.QPushButton("Close")
        close_btn.clicked.connect(dlg.close)
        btns = QtWidgets.QHBoxLayout()
        btns.addWidget(reset_btn); btns.addStretch(1); btns.addWidget(close_btn)
        grid.addLayout(btns, len(FONT_CATEGORIES), 0, 1, 3)
        dlg.setModal(False)
        dlg.show()

    # ── selection (for the property inspector) ───────────────────────

    def _select_panel(self, panel_key: str | None):
        """Mark a panel as selected and refresh the inspector. Called
        by Panel.mousePressEvent while in edit mode."""
        self._selected_panel_key = panel_key
        self._selected_widget = None
        insp = getattr(self, "_inspector", None)
        if insp is not None:
            insp.show_panel(panel_key)
        outl = getattr(self, "_outliner", None)
        if outl is not None:
            outl.select_key(panel_key)

    def _select_widget(self, widget):
        """Generic selection dispatch — the inspector renders a
        different property form depending on the widget's type.
        Currently understood: Panel (delegates to _select_panel),
        MC (inline motor-card editing). Anything else falls back to
        selecting the enclosing panel."""
        from .widgets import Panel as _P
        if isinstance(widget, _P):
            self._select_panel(widget.key)
            return
        if isinstance(widget, MC):
            self._selected_widget = widget
            self._selected_panel_key = None
            insp = getattr(self, "_inspector", None)
            if insp is not None and hasattr(insp, "show_mc"):
                insp.show_mc(widget)
            return
        # Fallback: find the enclosing Panel and select it.
        w = widget.parent() if hasattr(widget, "parent") else None
        while w is not None:
            if isinstance(w, _P):
                self._select_panel(w.key)
                return
            w = w.parent() if hasattr(w, "parent") else None

    def _refresh_outliner(self):
        """Rebuild the outliner tree from current panel/tab state.
        Called after add/remove/move/rename/tab changes so the tree
        stays in sync with the canvas. Cheap — the tree is small."""
        outl = getattr(self, "_outliner", None)
        if outl is not None:
            outl.refresh()

    # ── undo / redo ──────────────────────────────────────────────────

    _UNDO_MAX = 200

    def _record_op(self, desc: str, undo, redo):
        """Push an operation onto the undo stack. `undo` and `redo`
        are zero-arg callables that mutate the state. `redo` is what
        the user's action just did (already applied); `undo` reverses
        it. Recording clears the redo stack (linear history)."""
        if getattr(self, "_undo_in_progress", False):
            return
        self._undo_stack.append({"desc": desc, "undo": undo, "redo": redo})
        if len(self._undo_stack) > self._UNDO_MAX:
            self._undo_stack.pop(0)
        self._redo_stack.clear()

    def _undo(self):
        if not self._undo_stack:
            self.statusBar().showMessage("Nothing to undo.", 2000)
            return
        op = self._undo_stack.pop()
        self._undo_in_progress = True
        try:
            op["undo"]()
        except Exception as e:  # noqa: BLE001
            print(f"[UNDO] '{op['desc']}' failed: {e}")
            import traceback
            traceback.print_exc()
            self._undo_in_progress = False
            return
        self._undo_in_progress = False
        self._redo_stack.append(op)
        self.statusBar().showMessage(f"Undo: {op['desc']}", 3000)
        insp = getattr(self, "_inspector", None)
        if insp is not None and self._edit_mode:
            insp.refresh()
        outl = getattr(self, "_outliner", None)
        if outl is not None and self._edit_mode:
            outl.refresh()

    def _redo(self):
        if not self._redo_stack:
            self.statusBar().showMessage("Nothing to redo.", 2000)
            return
        op = self._redo_stack.pop()
        self._undo_in_progress = True
        try:
            op["redo"]()
        except Exception as e:  # noqa: BLE001
            print(f"[REDO] '{op['desc']}' failed: {e}")
            import traceback
            traceback.print_exc()
            self._undo_in_progress = False
            return
        self._undo_in_progress = False
        self._undo_stack.append(op)
        self.statusBar().showMessage(f"Redo: {op['desc']}", 3000)
        insp = getattr(self, "_inspector", None)
        if insp is not None and self._edit_mode:
            insp.refresh()
        outl = getattr(self, "_outliner", None)
        if outl is not None and self._edit_mode:
            outl.refresh()

    # ── view menu: dock visibility helpers ──────────────────────────

    def _toggle_dock_visible(self, which: str, on: bool):
        """Show/hide the inspector or outliner dock from the View menu.
        `which` is 'inspector' or 'outliner'."""
        dock = getattr(self, "_inspector" if which == "inspector"
                       else "_outliner", None)
        if dock is None:
            return
        dock.setVisible(bool(on))
        # If we're in view mode and the user explicitly opens the dock,
        # that's fine — nothing enforces hide here. The next toggle_edit
        # will revisit visibility only on edit-mode transitions.

    def _sync_view_menu(self):
        """Keep the View menu's checkable items in sync with each dock's
        actual visibility. Called after any transition."""
        for act, dock_attr in (
            (getattr(self, "_act_show_inspector", None), "_inspector"),
            (getattr(self, "_act_show_outliner",  None), "_outliner"),
        ):
            dock = getattr(self, dock_attr, None)
            if act is None or dock is None:
                continue
            act.blockSignals(True)
            act.setChecked(dock.isVisible())
            act.blockSignals(False)

    # ── edit mode ────────────────────────────────────────────────────

    def _toggle_edit(self, on):
        self._edit_mode = on
        # Edit mode is non-interactive: the guard swallows clicks / keys /
        # wheel inside panels and turns left-drags into moves.
        app = QtWidgets.QApplication.instance()
        if on:
            app.installEventFilter(self._edit_guard)
        else:
            self._edit_guard.cancel()
            app.removeEventFilter(self._edit_guard)
        def _set_edit_disabled(w):
            # Only re-enable widgets this toggle disabled: a QGMax button
            # mid-run or a motor card held disabled by its _able PV must
            # stay disabled when edit mode ends.
            if on:
                if w.isEnabled():
                    w.setEnabled(False)
                    w.setProperty("_bl_gui_edit_disabled", True)
            elif w.property("_bl_gui_edit_disabled"):
                w.setProperty("_bl_gui_edit_disabled", False)
                w.setEnabled(True)
        for p in self._panels.values():
            p.set_edit(on)
            for w in p.findChildren(QtWidgets.QPushButton):
                if not isinstance(w, CfgButton): _set_edit_disabled(w)
            for w in p.findChildren(QtWidgets.QLineEdit):
                # Plugin widgets (e.g. web view URL bar) can mark
                # themselves as always-enabled so their config field
                # stays editable while the panel is being repositioned.
                if w.property("_bl_gui_always_enabled"):
                    continue
                _set_edit_disabled(w)
            for w in p.findChildren(QtWidgets.QComboBox): _set_edit_disabled(w)
        # Enable "Edit PV..." right-click on each PVField while in edit mode
        for slot in self._pv_fields.values():
            for f in slot.values():
                f.set_edit_mode(on)
        # Keep every editor-only control's visibility in sync with mode.
        # Font slider / label are grouped separately below so a plain
        # font-scale change while in view mode still works via keyboard.
        for w in (self.add_panel_btn, self.add_tab_btn, self.add_widget_btn,
                  getattr(self, "new_layout_btn", None),
                  self._font_label_widget, self.font_slider, self.font_lbl):
            if w is not None:
                w.setVisible(on)
        # Property inspector: only useful in edit mode.
        insp = getattr(self, "_inspector", None)
        if insp is not None:
            insp.setVisible(on)
            if not on:
                # Clear selection when leaving edit mode so the panel
                # highlight (if any) doesn't linger.
                self._selected_panel_key = None
        # Outliner: also edit-only by default (navigation tool for
        # authoring). Users who want it during runtime can pop it
        # back out via the standard dock menu.
        outl = getattr(self, "_outliner", None)
        if outl is not None:
            outl.setVisible(on)
            if on:
                outl.refresh()
        self._sync_view_menu()
        for canvas in self._tab_canvases.values():
            if hasattr(canvas, "fit_to_panels"):
                canvas.fit_to_panels()
        # Reflect current state on the toggle button without re-firing.
        btn = getattr(self, "edit_toggle_btn", None)
        if btn is not None and btn.isChecked() != on:
            btn.blockSignals(True); btn.setChecked(on); btn.blockSignals(False)
        if on:
            self.statusBar().showMessage(
                "EDIT MODE — drag/resize panels, right-click panels/motors/PV fields to edit. "
                "Layout autosaves every 5 seconds while edit mode is on."
            )
            self.statusBar().setStyleSheet("background:#f39c12;color:#000;font-weight:bold;font-size:9pt;")
            self._start_edit_autosave()
        else:
            self._stop_edit_autosave()
            if self._save_layout():
                self.statusBar().showMessage("Layout saved.", 3000)
            else:
                self.statusBar().showMessage(
                    f"SAVE FAILED — {getattr(self, '_last_save_error', '')}", 10000)
            self.statusBar().setStyleSheet("")

    def _on_edit_toggle_clicked(self, checked: bool):
        """Top-bar Edit toggle handler. Allows switching modes at any
        time without relaunching. First time it's checked in a session
        launched without `edit`, we flip _allow_edit=True so the
        underlying gates in _toggle_edit's callers (autosave, etc.)
        recognise this session as an editor session."""
        if checked and not getattr(self, "_allow_edit", False):
            self._allow_edit = True
        self._toggle_edit(bool(checked))

    # ── edit-mode autosave (5s periodic while in edit mode) ─────────────
    _EDIT_AUTOSAVE_MS = 5000

    def _start_edit_autosave(self):
        t = getattr(self, "_edit_autosave_timer", None)
        if t is None:
            t = QtCore.QTimer(self)
            t.setInterval(self._EDIT_AUTOSAVE_MS)
            t.timeout.connect(self._edit_autosave_tick)
            self._edit_autosave_timer = t
        if not t.isActive():
            t.start()

    def _stop_edit_autosave(self):
        t = getattr(self, "_edit_autosave_timer", None)
        if t is not None and t.isActive():
            t.stop()

    def _edit_autosave_tick(self):
        if not getattr(self, "_edit_mode", False):
            return
        try:
            self._save_layout()
        except Exception as e:
            print(f"[AUTOSAVE] {e}")

    # ── save / load ──────────────────────────────────────────────────

    def _save_layout(self, path=None):
        """Write the layout. Returns True on success, False on failure
        (the error is printed) so callers can report it honestly."""
        # Capture current tab's window size
        cur_tab = self.tab_widget.tabText(self.tab_widget.currentIndex())
        if cur_tab and self.isVisible() and not (
                self.isMaximized() or self.isFullScreen()):
            self._tab_sizes[cur_tab] = (self.width(), self.height())
        data = {"_font_scale": self.font_slider.value(), "_tabs": self._tab_names(),
                "_tab_sizes": {k: list(v) for k, v in self._tab_sizes.items()},
                "_tab_label_fs": self._tab_label_font_size,
                # _deleted_panels is intentionally omitted from the save
                # format — absence from _panels is what marks a panel
                # as deleted (opt-in model). The loader still reads
                # _deleted_panels when present for backward compat with
                # legacy layouts, but new saves don't emit it.
                "_deleted_buttons": dict(getattr(self, "_deleted_buttons", {})),
                "_font_scales": dict(self._font_scales),
                "_panels": {}, "_tab_map": {}, "_buttons": {}, "_styles": {},
                "_title_fonts": {}, "_titles": {}, "_mcs": {}, "_pv_fields": {},
                "_custom_rows": self._custom_rows,
                "_deleted_fields": {b: list(v) for b, v in self._deleted_fields.items() if v},
                "_plugin_widgets": dict(getattr(self, "_plugin_widgets", {})),
                "_io_labels": {fid: labels[0].text()
                               for fid, labels in getattr(self, "_io_labels", {}).items()
                               if labels}}
        # PV-field assignments — save PV per field_id per panel.
        # Widgets that hold >1 PV (ValveField, PVField 'btn_pair') return a dict
        # from get_pvs_dict(); plain single-PV fields save as a bare string.
        for panel_key, slot in self._pv_fields.items():
            out = {}
            for fid, f in slot.items():
                d = f.get_pvs_dict() if hasattr(f, "get_pvs_dict") else None
                out[fid] = d if d is not None else getattr(f, "pv", "")
            data["_pv_fields"][panel_key] = out
        for k, p in self._panels.items():
            g = p.geometry()
            data["_panels"][k] = [g.x(), g.y(), g.width(), g.height()]
            # Skip _tab_map entries that just repeat the key's own
            # ::TabName suffix (the load path derives it from the key
            # when the entry is missing). Saves ~1 line per panel.
            key_tab = k.rsplit("::", 1)[-1] if "::" in k else None
            actual_tab = self._panel_tab_map.get(k, "")
            if actual_tab and actual_tab != key_tab:
                data["_tab_map"][k] = actual_tab
            # Skip _titles entries that equal the panel's base name
            # from its key (e.g. "Shutters::MicroCT" → default title
            # "Shutters"). Only genuine renames like "Machine" or
            # "Rotary Aerotech" survive.
            base_from_key = k.split("::")[0].split("#")[0]
            title = p.title_text()
            if title and title != base_from_key:
                data["_titles"][k] = title
            # Save panel title font
            import re
            tm = re.search(r'(\d+)\s*pt', p._title.styleSheet())
            if tm:
                data["_title_fonts"][k] = int(tm.group(1))
            # Always write an entry when this panel has any deletion
            # recorded — even an empty list, so the loader's merge loop
            # runs and honors _deleted_buttons. Without this, a panel
            # emptied by successive deletes would silently reset to its
            # defaults on next load.
            _del_here = getattr(self, "_deleted_buttons", {}).get(k)
            if p.custom_buttons or _del_here:
                data["_buttons"][k] = [b.to_dict() for b in p.custom_buttons]
            # Save motor cards (pv + label + custom-label flag) in on-screen
            # order. An emptied panel still saves [] so its preset's
            # default cards aren't rebuilt on load.
            panel_mcs = mcs_in_order(p)
            if panel_mcs or k in self._mc_touched:
                data["_mcs"][k] = [
                    {"label": mc._label, "pv": mc.pv, "custom": bool(mc._custom_label),
                     "twv": mc.twv.text()}
                    for mc in panel_mcs
                ]
            for btn in p.findChildren(QtWidgets.QPushButton):
                if isinstance(btn, CfgButton): continue
                bg = btn.property("_custom_bg")
                if bg:
                    btn_id = f"{k}|||{btn.text()}"
                    data["_styles"][btn_id] = {"bg": bg, "fg": btn.property("_custom_fg"),
                        "fs": btn.property("_custom_fs"), "w": btn.width(), "h": btn.height()}
        # Drop empty containers so a fresh save doesn't carry dozens
        # of `"key": {}` / `"key": []` lines. The load path already
        # uses `.get(key, {})` / `.get(key, [])` defaults, so absence
        # is equivalent to empty — pure noise reduction.
        if self._shaker_sync != _SHAKER_SYNC_DEFAULT:
            data["_shaker_sync"] = dict(self._shaker_sync)
        # User-drawn tables (lines + item cells), see table_layout.
        data["_tables"] = {}
        for k in sorted(self._panels):
            spec = _tables.table_spec(self._panels[k])
            if spec:
                data["_tables"][k] = spec
        _EMPTY_SKIP = ("_styles", "_custom_rows", "_deleted_fields", "_io_labels",
                       "_buttons", "_mcs", "_tab_map", "_titles",
                       "_title_fonts", "_deleted_buttons",
                       "_plugin_widgets", "_pv_fields", "_tables")
        for k in _EMPTY_SKIP:
            v = data.get(k)
            if isinstance(v, (dict, list)) and not v:
                data.pop(k, None)
        # Carry over top-level keys from the loaded file that this saver
        # doesn't produce. Without this the first Ctrl+S dropped e.g.
        # "_no_defaults", and the user copy (which wins on next load)
        # brought back every 32-ID default panel.
        for k, v in (getattr(self, "_layout_passthrough", None) or {}).items():
            if k not in data and k not in _EMPTY_SKIP \
                    and k not in _RETIRED_LAYOUT_KEYS and k != "_shaker_sync":
                data[k] = v
        # Panels listed in "_panels" is the opt-in set; an empty dict
        # must still be written so "delete every panel" survives reload.
        data["_panels"] = data.get("_panels") or {}
        # Always save to the per-user path — never overwrite the shared
        # bundled template. Create ~/.bl_gui/ on demand.
        lay_path = path or _user_lay_path()
        try:
            os.makedirs(os.path.dirname(lay_path), exist_ok=True)
            # Write via temp + rename + fsync so a crash mid-write can't
            # leave a truncated layout file on disk.
            tmp_path = lay_path + ".tmp"
            with open(tmp_path, "w") as f:
                json.dump(data, f, indent=2)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_path, lay_path)
            mc_total = sum(len(v) for v in data.get("_mcs", {}).values())
            btn_total = sum(len(v) for v in data.get("_buttons", {}).values())
            print(f"[SAVE] wrote {lay_path}  panels={len(data['_panels'])}  mcs={mc_total}  "
                  f"titles={len(data.get('_titles', {}))}  "
                  f"deleted={len(data.get('_deleted_panels', []))}  "
                  f"buttons={btn_total}  "
                  f"io_labels={len(data.get('_io_labels', {}))}")
            # Print a sample of what we just wrote so the user can verify
            # their edits actually landed in the file.
            tsample = {k: v for i, (k, v) in enumerate(
                data.get("_titles", {}).items()) if i < 6}
            print(f"[SAVE]   sample titles: {tsample}")
            iolabels = data.get("_io_labels", {})
            if iolabels:
                print(f"[SAVE]   io_labels: {iolabels}")
            return True
        except Exception as e:
            print(f"[SAVE] FAILED: {e}")
            import traceback
            traceback.print_exc()
            self._last_save_error = f"{lay_path}: {e}"
            return False

    def _load_layout(self):
        user_path = _user_lay_path()
        bundled_path = _bundled_lay_path()
        lay_path = _lay_path()
        print(f"[LOAD] user_path={user_path} exists={os.path.isfile(user_path)}")
        print(f"[LOAD] bundled_path={bundled_path} exists={os.path.isfile(bundled_path)}")
        print(f"[LOAD] using={lay_path}")
        if not os.path.isfile(lay_path):
            print(f"[LOAD] no file at {lay_path}, using defaults")
            return
        try:
            with open(lay_path) as f: data = json.load(f)
            self._layout_passthrough = dict(data)
            fs = data.get("_font_scale")
            if fs is not None: self.font_slider.setValue(int(fs))
            # Deliberately DO NOT read _nano_mode from the layout JSON.
            # The regime file (~/.bl_gui/regime.txt) is the single source
            # of truth; reading a stale layout value here would overwrite
            # what __init__ just loaded from the file.
            # Restore tab label font size
            tlfs = data.get("_tab_label_fs")
            if tlfs is not None:
                self._tab_label_font_size = int(tlfs)
                self._apply_tab_label_style()
            # Restore canvas sizes
            saved_sizes = data.get("_tab_sizes", {})
            for k, v in saved_sizes.items():
                if isinstance(v, list) and len(v) == 2:
                    self._tab_sizes[k] = tuple(v)
            # Restore extra tabs
            saved_tabs = data.get("_tabs")
            if saved_tabs:
                saved_set = set(saved_tabs)
                current_tabs = set(self._tab_names())
                # For every NEW tab the layout introduces, both create
                # the canvas AND populate it with the default panel set
                # (Shutters / Beam / Launchers / …). Without the
                # _build_all_panels call, the saved layout can reference
                # e.g. "Beam::MicroCT" but that key never existed, and
                # the loader would treat it as a stray plugin panel and
                # render it as an empty gray frame.
                for tab_name in saved_tabs:
                    if tab_name not in current_tabs:
                        self._create_tab(tab_name)
                        if not getattr(self, "_blank_layout", False):
                            self._build_all_panels(tab_name)
                # Remove default tabs that the layout omits — lets a
                # bundled JSON declare "single tab only" instead of
                # being forced to inherit User Mode / Expert Mode.
                # Iterate from the right so index shifts don't skip
                # neighbors.
                for j in range(self.tab_widget.count() - 1, -1, -1):
                    tname = self.tab_widget.tabText(j)
                    if tname not in saved_set:
                        # Drop every panel that lived on this tab, then
                        # the tab canvas itself.
                        for k in [k for k, t in self._panel_tab_map.items()
                                  if t == tname]:
                            self._remove_panel(k, record=False)
                        self._tab_canvases.pop(tname, None)
                        self._tab_sizes.pop(tname, None)
                        self.tab_widget.removeTab(j)
                for i, tab_name in enumerate(saved_tabs):
                    for j in range(self.tab_widget.count()):
                        if self.tab_widget.tabText(j) == tab_name:
                            if j != i: self.tab_widget.tabBar().moveTab(j, i)
                            break
            # Recreate duplicated panels (present in saved _panels but not built
            # by _build_all_panels). We need this before the other loops so that
            # their buttons, styles and MC data can target them.
            tab_map = data.get("_tab_map", {})
            mcs_saved = data.get("_mcs", {})
            panels_saved = data.get("_panels", {})
            # Bump _next_panel_id past any "#N" seen in saved panels OR in the
            # deleted-panels list, so future duplications cannot collide with
            # a previously-deleted key (which would then be silently dropped).
            import re
            max_id = self._next_panel_id
            for k in list(panels_saved.keys()) + list(data.get("_deleted_panels", [])):
                m = re.search(r"#(\d+)::", k)
                if m:
                    try:
                        max_id = max(max_id, int(m.group(1)))
                    except ValueError:
                        pass
            self._next_panel_id = max_id
            # First rebuild plugin widget panels (Web view etc.) from
            # _plugin_widgets so their panel keys exist before the
            # generic recreate-as-MC loop below claims them.
            plug = data.get("_plugin_widgets") or {}
            self._plugin_widgets = {}
            print(f"[LOAD] _plugin_widgets in JSON: {plug}")
            for pk, kind in plug.items():
                if pk in self._panels:
                    print(f"[LOAD] plugin {pk!r}: panel key already exists, skipping")
                    continue
                if pk in data.get("_deleted_panels", []):
                    print(f"[LOAD] plugin {pk!r}: in _deleted_panels, skipping")
                    continue
                # Fall back to the key's own ::TabName suffix when
                # _tab_map has no entry — save layer skips trivial
                # mappings to keep the JSON compact.
                tab_name = (tab_map.get(pk)
                            or (pk.rsplit("::", 1)[-1] if "::" in pk else None)
                            or _DEFAULT_TABS[-1])
                canvas = self._tab_canvases.get(tab_name)
                if canvas is None:
                    print(f"[LOAD] SKIP plugin (no canvas): {pk!r}  tab={tab_name!r} "
                          f"available_tabs={list(self._tab_canvases.keys())}")
                    continue
                # Point the current tab at the saved one so
                # _add_widget_from_registry (which reads current tab)
                # places the widget on the right canvas.
                for i in range(self.tab_widget.count()):
                    if self.tab_widget.tabText(i) == tab_name:
                        self.tab_widget.setCurrentIndex(i)
                        break
                base = pk.split("::")[0].split("#")[0]
                print(f"[LOAD] plugin: recreating {pk!r} kind={kind!r} "
                      f"on tab={tab_name!r} base={base!r}")
                self._add_widget_from_registry(kind, panel_name=base)
                print(f"[LOAD] plugin: after recreate, _panels has "
                      f"key {pk!r}: {pk in self._panels}")
            recreated = 0
            # Build a name-based fallback so panels created BEFORE the
            # _plugin_widgets tracking was added still come back as
            # plugin widgets instead of empty MC frames. Match on the
            # panel's default_name field in the registry.
            registry = self._widget_registry()
            plugin_default_names = {
                default_name: reg_key
                for reg_key, (default_name, _w, _h, _f) in registry.items()
            }
            for k, rect in panels_saved.items():
                if k in self._panels:
                    continue    # default panel, already exists
                if k in data.get("_deleted_panels", []):
                    continue    # user had deleted it
                # Same fallback: derive from key when tab_map omitted.
                tab_name = (tab_map.get(k)
                            or (k.rsplit("::", 1)[-1] if "::" in k else None)
                            or _DEFAULT_TABS[0])
                canvas = self._tab_canvases.get(tab_name)
                if canvas is None:
                    print(f"[LOAD] SKIP (no canvas): panel={k!r}  tab={tab_name!r}  "
                          f"available_tabs={list(self._tab_canvases.keys())}")
                    continue
                # Reconstruct a base title from the key: "Base#N::Tab" -> "Base"
                base = k.split("::")[0].split("#")[0]
                # Name-based auto-detection: any orphan panel whose base
                # name matches a plugin registry entry gets rebuilt as
                # that plugin. Covers layouts saved before we started
                # writing _plugin_widgets explicitly.
                matched_kind = plugin_default_names.get(base)
                if matched_kind is not None:
                    print(f"[LOAD] plugin (name-match): rebuilding {k!r} "
                          f"as {matched_kind!r}")
                    for i in range(self.tab_widget.count()):
                        if self.tab_widget.tabText(i) == tab_name:
                            self.tab_widget.setCurrentIndex(i); break
                    self._add_widget_from_registry(matched_kind, panel_name=base)
                    recreated += 1
                    continue
                # Preset name-match: if no atomic widget claimed this
                # base name, try the preset registry. Old-style default
                # panels (Shutters, Beam, Energy, …) were built by
                # _build_all_panels historically; under _no_defaults
                # (or once _build_all_panels goes away entirely) the
                # layout's _panels list is authoritative and each
                # declared panel is rebuilt via its preset builder
                # here. Saved [x,y,w,h] gets applied by the later
                # geometry loop, so we don't worry about placement.
                preset_entry = _wreg.preset_for_base(base)
                # A user copy ("Base#N") with its own motor list is NOT the
                # preset panel: rebuilding it through the preset made a
                # plain default panel, dropped the copy's motors, and the
                # next save removed the copy from the layout. Rebuild it
                # below as a copy with its saved motors instead.
                if preset_entry is not None and "#" in k.split("::")[0] \
                        and mcs_saved.get(k):
                    preset_entry = None
                if preset_entry is not None:
                    print(f"[LOAD] preset (name-match): rebuilding "
                          f"{k!r} via preset for {base!r}")
                    for i in range(self.tab_widget.count()):
                        if self.tab_widget.tabText(i) == tab_name:
                            self.tab_widget.setCurrentIndex(i); break
                    # Prime the shared bookkeeping dict so a builder
                    # body copied byte-for-byte from _build_all_panels
                    # doesn't KeyError on x/y/GAP/iy/ci.
                    self._build_state = {'x': 0, 'y': 0, 'GAP': 4,
                                         'iy': 0, 'ci': 0}
                    _def_name, _w, _h, builder = preset_entry
                    keys_before_build = set(self._panels.keys())
                    try:
                        builder(self, tab_name)
                        recreated += 1
                    except Exception as e:  # noqa: BLE001
                        print(f"[LOAD] preset build failed for {k!r}: {e}")
                        import traceback
                        traceback.print_exc()
                        continue
                    # The builder calls _make_panel → _unique_key,
                    # which allocates the FIRST free key of the base
                    # name (e.g. "Launchers::Expert Mode"). If the
                    # saved key uses a duplicate-suffix like
                    # "Launchers#7::Expert Mode" — and no earlier
                    # panel had reserved the base key — the built
                    # panel gets the wrong key, and the geometry /
                    # buttons / mcs / pv_fields loops below can't
                    # find it. Rename the just-built panel(s) so
                    # their keys match the saved keys.
                    new_keys = [nk for nk in self._panels
                                if nk not in keys_before_build]
                    if len(new_keys) == 1 and new_keys[0] != k:
                        self._rekey_panel(new_keys[0], k)
                    continue
                # A panel with no preset: rebuilt from its saved motor list
                # (motor panels have no built-in presets). Saved titles are
                # applied later; one equal to the base name isn't saved, so
                # the base is the right default — a user duplicate "#N"
                # keeps its historical "(copy)" default and look.
                is_copy = "#" in k.split("::")[0]
                new_p = Panel(base + " (copy)" if is_copy else base, k, canvas)
                # Use the saved MC list to decide layout orientation + contents
                mc_list = mcs_saved.get(k, [])
                # A layout may name the layout of a panel that has no preset:
                # "_panel_layout": {key: "form" | "vbox" | "hbox" | "grid"}.
                want = (data.get("_panel_layout") or {}).get(k)
                if want == "form":
                    lay = QtWidgets.QFormLayout(new_p)
                elif want == "grid":
                    lay = QtWidgets.QGridLayout(new_p)
                elif want == "hbox" or (want is None and mc_list):
                    lay = QtWidgets.QHBoxLayout(new_p)
                else:
                    lay = QtWidgets.QVBoxLayout(new_p)
                if want in ("form", "grid"):
                    lay.setContentsMargins(6, 22, 6, 6)
                    lay.setSpacing(4)
                elif mc_list and not is_copy:
                    lay.setContentsMargins(4, 20, 4, 4)   # former motor-group look
                else:
                    lay.setContentsMargins(6, 22, 6, 6)
                lay.setSpacing(3)
                for md in mc_list:
                    mc = MC(md.get("label", ""), md.get("pv", ""))
                    mc._custom_label = bool(md.get("custom"))
                    saved_twv = md.get("twv")
                    if saved_twv: mc.twv.setText(saved_twv)
                    lay.addWidget(mc)
                    self.mcs.append(mc)
                if isinstance(lay, QtWidgets.QBoxLayout) and (is_copy or not mc_list):
                    lay.addStretch()
                if self.isVisible():
                    new_p.show()  # runtime — safe to show now
                self._panels[k] = new_p
                self._panel_tab_map[k] = tab_name
                recreated += 1
                print(f"[LOAD] recreated duplicated panel: {k!r}  tab={tab_name!r}  mcs={len(mc_list)}")
            # Panel positions (now includes the restored duplicates)
            for k, rect in panels_saved.items():
                p = self._panels.get(k)
                if p and isinstance(rect, list) and len(rect) == 4: p.setGeometry(*rect)
            # Opt-in panel model: if the layout listed ANY panels in
            # _panels, treat that set as authoritative — every built
            # default whose key is NOT listed is dropped. That means
            # the JSON only has to say what's THERE, not what's hidden;
            # a MicroCT layout doesn't carry a 26-entry "TXM panels
            # that should not appear" list.
            #
            # _deleted_panels is still honored for backward compat with
            # older saves and for the in-session tracking of edit-mode
            # removals (self._deleted_panels), but on modern saves it
            # will typically be empty because everything is derivable
            # from _panels absence.
            deleted = data.get("_deleted_panels", [])
            self._deleted_panels = list(deleted)
            # "_panels": {} (user deleted everything) is still an opt-in
            # list — an empty one. Only a missing key means "no list".
            keep_keys = set(panels_saved.keys()) if "_panels" in data else None
            for k in list(self._panels.keys()):
                if k in deleted:
                    self._remove_panel(k, record=False)
                elif keep_keys is not None and k not in keep_keys:
                    # Built by _build_all_panels but not requested by
                    # the saved layout — silently drop it.
                    self._remove_panel(k, record=False)
            # Restore panel titles (renames)
            titles_saved = data.get("_titles", {})
            for k, title in titles_saved.items():
                p = self._panels.get(k)
                if p and isinstance(title, str) and title:
                    p._title.setText(title)
                    p._title.adjustSize()
            # Restore panel title fonts
            title_fonts = data.get("_title_fonts", {})
            for k, fs in title_fonts.items():
                p = self._panels.get(k)
                if p:
                    p._title.setStyleSheet(
                        f"color: #73dfff; font-weight:bold;font-size:{fs}pt; background: transparent; padding: 2px 6px;"
                    )
                    p._title.adjustSize()
            # Custom buttons — if the saved layout has buttons for a panel,
            # they REPLACE the default buttons built by _build_all_panels
            # (Launchers / Displays panels seed defaults into
            # p.custom_buttons so the user can edit them; without this
            # replacement we'd end up with duplicates after a save).
            buttons = data.get("_buttons", {})
            # Load user-deleted-button records so we can suppress them
            # during the default-merge below. Format:
            # {panel_key: [{"label": ..., "action": ...}, ...]}
            self._deleted_buttons = {
                k: list(v) for k, v in (data.get("_deleted_buttons") or {}).items()
            }
            # Optional per-panel grid-column override — lets a layout
            # declare `_panel_grid_cols: {panel_key: N}` to override
            # the preset's baked-in column count. Set N=1 to stack a
            # button panel vertically without changing the preset.
            grid_cols_override = data.get("_panel_grid_cols") or {}
            for panel_key, btn_list in buttons.items():
                p = self._panels.get(panel_key)
                if not p:
                    if "Presets" in panel_key:
                        print(f"[BTNS] skip {panel_key!r}: no panel")
                    continue
                if "Presets" in panel_key:
                    print(f"[BTNS] {panel_key!r}: saved btn_list has "
                          f"{len(btn_list)} entries: "
                          f"{[b.get('label') for b in btn_list]}")
                    print(f"[BTNS] {panel_key!r}: BEFORE WIPE "
                          f"layout={type(p.layout()).__name__ if p.layout() is not None else 'None'} "
                          f"custom_buttons={len(p.custom_buttons)}")
                # Wipe existing p.custom_buttons — deleteLater without
                # setParent(None) so we don't accidentally detach the
                # widget from its layout via reparent side-effects.
                # takeAt on the layout would drain everything but
                # earlier experiments (nuclear wipe) suggested some
                # side-effect was nulling the layout. Keeping the
                # simple deleteLater path.
                for existing in list(p.custom_buttons):
                    # Take it out of its layout now: deleteLater alone
                    # left it occupying its grid cell / box slot until the
                    # event loop ran, so the rebuilt buttons overlapped it
                    # (and grid-cell placement saw phantom occupants).
                    lay_b = layout_containing(p.layout(), existing)
                    if lay_b is not None:
                        lay_b.removeWidget(existing)
                    existing.hide()
                    existing.deleteLater()
                p.custom_buttons.clear()
                if "Presets" in panel_key:
                    print(f"[BTNS] {panel_key!r}: AFTER WIPE "
                          f"layout={type(p.layout()).__name__ if p.layout() is not None else 'None'}")
                cols = grid_cols_override.get(panel_key,
                                              getattr(p, "_grid_cols", None))
                defaults = getattr(p, "_cfg_btn_defaults", None)
                default_specs = getattr(p, "_default_btn_specs", [])
                # Merge: if the saved list is missing any default button,
                # append it. Each spec is (label, cmd) = shell default,
                # or (label, action_type, action) for e.g. caput presets.
                # Match by label OR action so renames don't duplicate.
                # Skip any default whose (label, action) matches a
                # record in _deleted_buttons — otherwise buttons the
                # user removed in edit mode would come back on reload.
                saved_labels = {bd.get("label") for bd in btn_list}
                saved_actions = {bd.get("action") for bd in btn_list}
                deleted_here = self._deleted_buttons.get(panel_key, [])
                deleted_pairs = {(d.get("label"), d.get("action"))
                                 for d in deleted_here}
                merged = list(btn_list)
                for spec in default_specs:
                    if len(spec) == 3:
                        lbl, atype, cmd = spec
                    else:
                        lbl, cmd = spec; atype = "shell"
                    if lbl in saved_labels or cmd in saved_actions:
                        continue
                    if (lbl, cmd) in deleted_pairs:
                        continue
                    merged.append({"label": lbl, "type": atype, "action": cmd,
                                   "bg": defaults[0] if defaults else "#2d2d2d",
                                   "fg": defaults[1] if defaults else "#e0e0e0",
                                   "font_size": defaults[2] if defaults else 9})
                if "Presets" in panel_key:
                    print(f"[BTNS] {panel_key!r}: merged={len(merged)} "
                          f"labels={[b.get('label') for b in merged]}")
                    print(f"[BTNS] {panel_key!r}: panel layout is "
                          f"{type(p.layout()).__name__ if p.layout() is not None else 'None'}, "
                          f"panel geom={p.geometry()!r}, "
                          f"panel visible={p.isVisible()}")
                # If the panel has no layout at this point (preset
                # builder never installed one, or something removed
                # it in between), install a fresh one — otherwise
                # every button would fall into the `btn.move(10, 30)`
                # fallback and stack on top of each other (the actual
                # cause of Nano-behind-Micro reported by the user).
                lay = p.layout()
                if lay is None:
                    if cols and cols == 1:
                        lay = QtWidgets.QVBoxLayout()
                    elif cols and cols > 1:
                        lay = QtWidgets.QGridLayout()
                    else:
                        lay = QtWidgets.QHBoxLayout()
                    lay.setContentsMargins(6, 22, 6, 6); lay.setSpacing(4)
                    p.setLayout(lay)
                    if "Presets" in panel_key:
                        print(f"[BTNS] {panel_key!r}: installed fresh "
                              f"{type(lay).__name__} because panel had no layout")
                for idx, bd in enumerate(merged):
                    btn = CfgButton.from_dict(bd, p)
                    btn.setMinimumHeight(34)
                    # Only override style when the saved colour is the
                    # stale default "#2d2d2d" from a pre-refresh save —
                    # otherwise respect whatever the user set.
                    if defaults and bd.get("bg") in ("#2d2d2d", None):
                        btn._bg, btn._fg, btn._font_size = defaults
                        btn._apply_style()
                    # Re-wire the Nano/Micro preset handler that _build_
                    # all_panels attached at initial construction — the
                    # button was destroyed above and recreated fresh via
                    # CfgButton.from_dict, so any prior connection is
                    # gone. Without this, clicking Nano/Micro fires only
                    # the caput and never writes ~/.bl_gui/regime.txt.
                    action = getattr(btn, "action", "") or ""
                    if "MoveAllIn" in action or "MoveAllOut" in action:
                        btn.clicked.connect(
                            lambda _=False, b=btn: self._on_preset_clicked(b))
                    lay = p.layout()
                    if isinstance(lay, QtWidgets.QGridLayout) and cols:
                        lay.addWidget(btn, idx // cols, idx % cols)
                    elif lay is not None:   # an empty QLayout is falsy (len == 0)
                        lay.addWidget(btn)
                    else:
                        btn.move(10, 30)
                    btn.show(); p.custom_buttons.append(btn)
                    if "Presets" in panel_key:
                        print(f"[BTNS]   added #{idx} label={bd.get('label')!r} "
                              f"visible={btn.isVisible()} geom={btn.geometry()!r} "
                              f"parent={btn.parent().__class__.__name__ if btn.parent() else 'None'}")
            # Per-button styles
            styles = data.get("_styles", {})
            for btn_id, sty in styles.items():
                # Support both new ||| separator and old :: separator
                if "|||" in btn_id:
                    parts = btn_id.split("|||", 1)
                else:
                    parts = btn_id.split("::", 1)
                if len(parts) != 2: continue
                panel_key, btn_text = parts
                p = self._panels.get(panel_key)
                if not p: continue
                for btn in p.findChildren(QtWidgets.QPushButton):
                    if isinstance(btn, CfgButton): continue
                    if btn.text() == btn_text:
                        bg=sty.get("bg","#2d2d2d"); fg=sty.get("fg","#e0e0e0"); ffs=sty.get("fs",9)
                        btn.setStyleSheet(f"background:{bg};color:{fg};font-size:{ffs}pt;border:1px solid #404040;border-radius:3px;padding:4px 8px;")
                        btn.setProperty("_custom_bg",bg); btn.setProperty("_custom_fg",fg); btn.setProperty("_custom_fs",ffs)
                        w=sty.get("w"); h=sty.get("h")
                        if w and h: btn.setMinimumSize(w,h); btn.setMaximumSize(w,h)
                        break
            # Motor cards: WIPE the panel's default MCs (built by _build_all_panels)
            # and rebuild the exact list that was saved. This is the only correct
            # strategy because deletes/duplicates can change the MC count — mapping
            # saved entries onto defaults by index causes every motor after the
            # change to shift and show wrong labels/PVs on restart.
            mcs_saved = data.get("_mcs", {})
            self._mc_touched = set(mcs_saved)
            for panel_key, mc_list in mcs_saved.items():
                p = self._panels.get(panel_key)
                if not p: continue
                # Saved cards go where the preset's cards were (same
                # layout, same starting slot); a panel without cards gets
                # them appended, in whatever layout type it has.
                existing = mcs_in_order(p)
                container = start = None
                if existing:
                    container = layout_containing(p.layout(), existing[0])
                    if container is not None:
                        start = slot_of(container, existing[0])
                # Drop every existing MC from this panel and from self.mcs
                for existing_mc in existing:
                    try: self.mcs.remove(existing_mc)
                    except ValueError: pass
                    lay_e = layout_containing(p.layout(), existing_mc)
                    if lay_e is not None:
                        detach(lay_e, existing_mc)
                    existing_mc.setParent(None)
                    existing_mc.deleteLater()
                if not mc_list: continue
                if container is None:
                    container = mc_container(p)
                # Rebuild from the saved list (preserving order)
                for idx, mc_data in enumerate(mc_list):
                    mc = MC(mc_data.get("label", ""), mc_data.get("pv", ""))
                    if mc_data.get("custom"):
                        mc._custom_label = True
                    saved_twv = mc_data.get("twv")
                    if saved_twv: mc.twv.setText(saved_twv)
                    insert_at(container, None if start is None else start + idx, mc)
                    self.mcs.append(mc)
            ss = data.get("_shaker_sync") or {}
            try:
                cyc = max(1, int(ss.get("cycles", 1)))
            except (TypeError, ValueError):
                cyc = 1
            self._set_shaker_sync(enabled=bool(ss.get("enabled", True)), cycles=cyc)
            # Built-in rows the user deleted. Applied BEFORE custom rows are
            # restored so a user-added row can never be caught by this.
            self._deleted_fields = {}
            for base, fids in (data.get("_deleted_fields") or {}).items():
                for fid in fids:
                    for k, slot in list(self._pv_fields.items()):
                        if k.split("::")[0] == base and slot.get(fid) is not None:
                            self._remove_field_row(k, slot[fid])
                    self._deleted_fields.setdefault(base, []).append(fid)
            # User-added PV rows (from 'Add PV Row...' in edit mode)
            saved_custom = data.get("_custom_rows", {})
            self._custom_rows = {}   # rebuild from the saved config below
            for panel_key, rows in saved_custom.items():
                p = self._panels.get(panel_key)
                if p is None: continue
                for row_cfg in rows:
                    try:
                        self._add_custom_pv_row(p, row_cfg, record=True)
                    except Exception as ex:
                        print(f"[LOAD] skipping bad custom row on {panel_key}: {ex}")
            # Panels laid out by "_panel_layout" as a form: saved buttons were
            # added before the custom rows; put them back below the rows.
            for panel_key, want in (data.get("_panel_layout") or {}).items():
                p = self._panels.get(panel_key)
                lay = p.layout() if p is not None else None
                if want != "form" or not isinstance(lay, QtWidgets.QFormLayout):
                    continue
                for btn in list(p.custom_buttons):
                    if lay.indexOf(btn) >= 0:
                        lay.takeRow(btn)
                        lay.addRow(btn)
            # PV-field assignments (Energy, Valves, etc.) — override defaults
            # per field_id. Accept both the simple string form (plain PVField)
            # and the dict form (ValveField).
            pv_fields_saved = data.get("_pv_fields", {})
            for panel_key, fields in pv_fields_saved.items():
                slot = self._pv_fields.get(panel_key)
                if not slot:
                    continue
                for fid, saved in fields.items():
                    f = slot.get(fid)
                    if f is None:
                        continue
                    try:
                        self._apply_saved_pv(f, saved)
                    except Exception as ex:  # noqa: BLE001
                        print(f"[LOAD] PV field {panel_key}/{fid}: {ex}")
            # User-drawn tables — last, once every row / button / custom
            # row of the panel exists.
            for panel_key, spec in (data.get("_tables") or {}).items():
                p = self._panels.get(panel_key)
                if p is None:
                    continue
                try:
                    _tables.apply_spec(p, spec)
                    p.table_changed()
                except Exception as ex:  # noqa: BLE001
                    print(f"[LOAD] table for {panel_key!r} failed: {ex}")
            # Restore renamed In/Out panel header labels (all tabs at once).
            io_labels_saved = data.get("_io_labels", {})
            for fid, text in io_labels_saved.items():
                labels = getattr(self, "_io_labels", {}).get(fid) or []
                if isinstance(text, str) and text:
                    for l in labels:
                        l.setText(text)
            # Restore per-category font scales (titles / labels / values
            # / buttons). Widgets have just been built at their base pt
            # sizes, so apply each saved scale as one factor pass.
            saved_scales = data.get("_font_scales") or {}
            for cat in FONT_CATEGORIES:
                v = saved_scales.get(cat)
                if isinstance(v, (int, float)) and v > 0:
                    self._font_scales[cat] = float(v)
            self._apply_all_font_scales_from_current()
            mc_total = sum(len(v) for v in mcs_saved.values())
            btn_total = sum(len(v) for v in data.get("_buttons", {}).values())
            iolabels = data.get("_io_labels", {})
            print(f"[LOAD] read {lay_path}  panels={len(data.get('_panels', {}))}  "
                  f"mcs={mc_total}  titles={len(data.get('_titles', {}))}  "
                  f"deleted={len(data.get('_deleted_panels', []))}  "
                  f"buttons={btn_total}  io_labels={len(iolabels)}")
            tsample = {k: v for i, (k, v) in enumerate(
                data.get("_titles", {}).items()) if i < 6}
            print(f"[LOAD]   sample titles: {tsample}")
            if iolabels:
                print(f"[LOAD]   io_labels: {iolabels}")
        except Exception as e:
            print(f"[LOAD] FAILED: {e}")
            import traceback
            traceback.print_exc()

    # ── PV engine ────────────────────────────────────────────────────

    def _start_monitors(self):
        self._pve = PVEngine(self); self._pve.updated.connect(self._on_pv)
        pvs = set()
        for m in self.mcs: pvs.update(m.get_pvs())
        # Shaker Auto follows the real exposure — only subscribe when the
        # layout actually has a shaker, so other beamlines don't get a
        # dead 32-ID PV.
        if any(s.get("shaker_freq") is not None for s in self._pv_fields.values()):
            pvs.add(_CAM_EXPOSURE_RBV)
        # Auto pixel size: only when the layout shows the pixel-size PV.
        if self._pixel_size_auto_enabled():
            from .beamlines.bl32id import pixel_size as _ps
            pvs.update((_ps.ENERGY_PV, _ps.BINNING_PV, _ps.DISTANCE_PV))
        # All non-motor readbacks/setpoints/LEDs/combos come from PVFields now
        for slot in self._pv_fields.values():
            for f in slot.values():
                pvs.update(f.monitored_pvs())
        pv_list = list(pvs)
        print(f"[PV] monitoring {len(pv_list)} PVs...")
        # Do the monitor setup off the GUI thread. Each pvaccess Channel()
        # and startMonitor() call can block on CA discovery (especially if
        # some IOCs are down), and serially subscribing 300+ PVs on the
        # main thread freezes the window for seconds to minutes.
        import threading
        threading.Thread(target=self._pve.monitor_many, args=(pv_list,),
                         daemon=True, name="pv-monitor-setup").start()
        # Kick off the hourly snapshot autosaver as soon as the PV
        # engine exists. First tick fires after the interval so the
        # very first snapshot has real PV data (not the pre-monitor
        # empty-cache) to compare against.
        self._start_snapshot_autosaver()

    # ── Snapshot autosaver ────────────────────────────────────────
    _SNAPSHOT_INTERVAL_MS = 60 * 60 * 1000   # 1 hour

    def _start_snapshot_autosaver(self):
        if getattr(self, "_snap_timer", None) is not None:
            return
        self._snap_timer = QtCore.QTimer(self)
        self._snap_timer.setInterval(self._SNAPSHOT_INTERVAL_MS)
        self._snap_timer.timeout.connect(self._snapshot_tick)
        self._snap_timer.start()
        print(f"[SNAPSHOT] autosaver armed — {self._SNAPSHOT_INTERVAL_MS/1000/60:g} min interval")

    def _snapshot_tick(self):
        """One-hour tick. Take a fresh sample, compare against the
        most recent saved snapshot, write only if anything changed."""
        from . import snapshot as _snap
        if not hasattr(self, "_pve"):
            return
        pv_names = self._pve.monitored()
        if not pv_names:
            print("[SNAPSHOT] tick skipped: no PVs monitored yet")
            return
        # Monitor cache, not pve.get(): a blocking CA get per PV on the GUI
        # thread froze the window every hour when IOCs were down.
        curr = _snap.take_snapshot(pv_names, self._pve.cached)
        prev = _snap.newest_snapshot()
        changed = _snap.diff_pv_values(prev or {}, curr)
        # First-ever tick has prev=None → always saves. Subsequent
        # ticks with zero change do nothing.
        if prev is not None and not changed:
            print("[SNAPSHOT] tick: no PV changes, skipping save")
            return
        path, offset = _snap.save_snapshot(curr)
        print(f"[SNAPSHOT] saved {path}@{offset}  "
              f"({len(curr.get('pvs') or {})} PVs, {len(changed)} changed)")

    def _open_snapshot_window(self):
        from .snapshot_window import launch as _snap_launch
        _snap_launch(parent=self)

    def _open_new_layout_dialog(self):
        """Create a blank layout file in ~/.bl_gui/ from the top-bar
        button, without needing the CLI. The new layout uses
        _no_defaults so the canvas starts truly empty (nothing to
        delete first). This session keeps its current layout — the
        user must relaunch `bl_gui edit <name>` to switch into the
        newly created one."""
        name, ok = QtWidgets.QInputDialog.getText(
            self, "New Layout",
            "Layout name (letters, digits, dash or underscore):",
            QtWidgets.QLineEdit.Normal, "")
        if not ok:
            return
        name = name.strip()
        if not name:
            return
        if not re.match(r"^[A-Za-z0-9._-]+$", name):
            QtWidgets.QMessageBox.warning(
                self, "Invalid Name",
                "Layout name may contain only letters, digits, "
                "dot, dash, or underscore.")
            return
        # Strip a trailing .json so the user can type either form.
        if name.endswith(".json"):
            name = name[:-5]
        user_dir = os.path.expanduser("~/.bl_gui")
        path = os.path.join(user_dir, f"{name}.json")
        if os.path.isfile(path):
            reply = QtWidgets.QMessageBox.question(
                self, "Layout Exists",
                f"{path} already exists.\n\n"
                f"Overwrite it with a fresh blank layout?",
                QtWidgets.QMessageBox.Yes | QtWidgets.QMessageBox.No,
                QtWidgets.QMessageBox.No)
            if reply != QtWidgets.QMessageBox.Yes:
                return
        try:
            os.makedirs(user_dir, exist_ok=True)
            starter = {
                "_no_defaults": True,
                "_tabs": ["Main"],
                "_tab_sizes": {"Main": [1200, 720]},
                "_tab_label_fs": 10,
                "_panels": {},
            }
            # Atomic write — same pattern _save_layout uses.
            tmp = path + ".tmp"
            with open(tmp, "w") as fh:
                json.dump(starter, fh, indent=2)
                fh.flush(); os.fsync(fh.fileno())
            os.replace(tmp, path)
        except Exception as e:  # noqa: BLE001
            QtWidgets.QMessageBox.critical(
                self, "Save Failed",
                f"Could not create {path}:\n{e}")
            return
        QtWidgets.QMessageBox.information(
            self, "Layout Created",
            f"Created {path}\n\n"
            f"To open it, quit this window and relaunch:\n"
            f"    bl_gui edit {name}\n"
            f"\nThis session keeps its current layout untouched.")

    @QtCore.pyqtSlot(str, str)
    def _on_pv(self, pv_name, value):
        if pv_name == _CAM_EXPOSURE_RBV:
            self._cam_exposure_last = value
            self._shaker_follow_exposure(value)
        if pv_name in self._PIXEL_INPUTS:
            self._pixel_inputs[pv_name] = value
            self._schedule_pixel_size()
        # Motors — update all copies
        for m in self.mcs:
            if pv_name.startswith(m.pv + "."):
                field = pv_name[len(m.pv) + 1:]
                m.apply_one(field, value)
            elif pv_name == f"{m.pv}_able":
                # APS convention: 0/"Enable" = enabled, 1/"Disable" = disabled
                enabled = value in ("0", "0.0", "Enable", "Enabled")
                m.set_enabled(enabled)

        # PVField / ValveField rows — fan out to every field bound to this PV
        for slot in self._pv_fields.values():
            for f in slot.values():
                if getattr(f, "pv", None) == pv_name or \
                   getattr(f, "status_pv", None) == pv_name:
                    f.update_value(value)

    # ── automatic image pixel size (32-ID TXM) ────────────────────────
    # Recomputed from mono energy, camera binning and Det Z with the TXM
    # optics-calculator formula (beamlines/bl32id/pixel_size.py) and
    # written to 32id:TXMOptics:ImagePixelSize in MICRONS (the record's EGU
    # and the unit the HDF attribute documents), the PV shown in the
    # Camera panel and saved with every scan.
    _PIXEL_INPUTS = frozenset(("32ida:BraggERdbkAO", "32idbSP1:cam1:BinX_RBV",
                               "32idbSoft:m1.RBV"))

    def _pixel_size_auto_enabled(self):
        from .beamlines.bl32id import pixel_size as _ps
        return any(getattr(f, "pv", None) == _ps.PIXEL_SIZE_PV
                   for slot in self._pv_fields.values() for f in slot.values())

    def _schedule_pixel_size(self):
        # Coalesce: Det Z RBV streams while the detector moves.
        t = getattr(self, "_pixel_timer", None)
        if t is None:
            t = QtCore.QTimer(self)
            t.setSingleShot(True)
            t.setInterval(500)
            t.timeout.connect(self._update_pixel_size)
            self._pixel_timer = t
        if not t.isActive():
            t.start()

    def _update_pixel_size(self):
        from .beamlines.bl32id import pixel_size as _ps
        if not self._pixel_size_auto_enabled():
            return
        vals = self._pixel_inputs
        px = _ps.effective_pixel_um(vals.get(_ps.ENERGY_PV), vals.get(_ps.BINNING_PV),
                                    vals.get(_ps.DISTANCE_PV))
        if px is None:
            return
        txt = f"{px:.5f}"           # µm, 0.01 nm resolution
        if txt == getattr(self, "_pixel_last_written", None):
            return
        self._pixel_last_written = txt
        print(f"[PIXEL] E={vals.get(_ps.ENERGY_PV)} keV bin={vals.get(_ps.BINNING_PV)} "
              f"DetZ={vals.get(_ps.DISTANCE_PV)} mm -> {_ps.PIXEL_SIZE_PV} = {txt} um "
              f"({px * 1000:.2f} nm)")
        caput_bg(_ps.PIXEL_SIZE_PV, txt)

    def closeEvent(self, event):
        # If we are closing from inside edit mode, save — otherwise every
        # edit done in-session would silently vanish on window-close.
        # In view mode we still do NOT save so a closed-without-Ctrl+S
        # cannot stomp on an externally hand-edited layout.json.
        # aboutToQuit also routes here, so only run the teardown once.
        if getattr(self, "_closed", False):
            event.accept()
            return
        self._closed = True
        if getattr(self, "_edit_mode", False):
            try: self._save_layout()
            except Exception as e: print(f"[SAVE] close-event save failed: {e}")
        for t in ("_qgmax_timer", "_snap_timer", "_energy_wait_timer",
                  "_edit_autosave_timer", "_pixel_timer"):
            timer = getattr(self, t, None)
            try:
                if timer is not None:
                    timer.stop()
            except Exception:
                pass
        h = getattr(self, "_harmonic", None)
        if h is not None:
            try: h.set_enabled(False)
            except Exception as e: print(f"[CLOSE] harmonic stop failed: {e}")
        if hasattr(self, '_pve'):
            try: self._pve.stop_all()
            except Exception as e: print(f"[CLOSE] PV teardown failed: {e}")
        event.accept()

    def _explicit_save_layout(self):
        """User-triggered save — the ONLY way the layout file gets written
        outside of the edit-mode exit. Shows a confirmation in the status
        bar so the user sees it happened."""
        ok = self._save_layout()
        try:
            if ok:
                self.statusBar().showMessage(f"Saved layout to {_user_lay_path()}", 4000)
            else:
                self.statusBar().showMessage(
                    f"SAVE FAILED — {getattr(self, '_last_save_error', '')}", 10000)
        except Exception:
            pass

    def _save_layout_as(self):
        """File → Save Layout As… — prompt for a new name/path, write
        the current layout there, then rebind this session so all
        subsequent saves go to the new file. The window title and
        self._bl_name update to the new basename. Does not touch the
        old file."""
        global _SAVE_PATH_OVERRIDE
        default_dir = os.path.expanduser("~/.bl_gui")
        os.makedirs(default_dir, exist_ok=True)
        default_path = os.path.join(default_dir, f"{self._bl_name}.json")
        path, _ = QtWidgets.QFileDialog.getSaveFileName(
            self, "Save Layout As", default_path,
            "Layout JSON (*.json);;All files (*)")
        if not path:
            return
        if not path.endswith(".json"):
            path += ".json"
        target = os.path.abspath(path)
        target_dir = os.path.dirname(target)
        target_base = os.path.basename(target)
        # If the user chose a path outside ~/.bl_gui/, warn — the
        # normal load flow only searches ~/.bl_gui/ + bundled dirs, so
        # a file elsewhere won't be found on next launch unless they
        # pass the absolute path on the CLI.
        if os.path.abspath(target_dir) != os.path.abspath(default_dir):
            reply = QtWidgets.QMessageBox.question(
                self, "Non-standard location",
                f"You chose {target_dir}, which is not the "
                f"~/.bl_gui/ directory bl_gui searches by default.\n\n"
                f"The file will be written, but relaunching with "
                f"just its basename won't find it — you'll need to "
                f"pass the absolute path to `bl_gui`.\n\nContinue?",
                QtWidgets.QMessageBox.Yes | QtWidgets.QMessageBox.No,
                QtWidgets.QMessageBox.Yes)
            if reply != QtWidgets.QMessageBox.Yes:
                return
        if not self._save_layout(path=target):
            QtWidgets.QMessageBox.critical(
                self, "Save Failed",
                f"Could not save to {target}:\n"
                f"{getattr(self, '_last_save_error', '')}")
            return
        # Commit the rebind only after the write succeeded: every later
        # save in this session goes to exactly `target`.
        _SAVE_PATH_OVERRIDE = target
        _theme_mod._LAY = target
        # Success — commit the rebind so future Ctrl+S goes to the
        # new file, and refresh the title.
        new_bl_name = os.path.splitext(target_base)[0]
        self._bl_name = new_bl_name
        self.setWindowTitle(new_bl_name)
        if getattr(self, "_title_lbl", None) is not None:
            self._title_lbl.setText(new_bl_name)
        self.statusBar().showMessage(
            f"Saved as {target} — future saves go here", 5000)
        print(f"[SAVE-AS] rebound to {target}")

    def _rename_io_label_by_fid(self, fid):
        """Rename every In/Out label that shares this fid across tabs.
        Triggered by right-click on any In/Out header label."""
        labels = getattr(self, "_io_labels", {}).get(fid) or []
        if not labels:
            return
        current = labels[0].text()
        text, ok = QtWidgets.QInputDialog.getText(
            self, "Rename", f"New label for {fid}:",
            QtWidgets.QLineEdit.Normal, current)
        if ok and text.strip():
            for l in labels:
                l.setText(text.strip())

    def _on_all_stop(self):
        """ALL STOP: stops motors (via TXMOptics:AllStop), the condenser
        shaker, the camera acquisition, and drops the He PLC analog
        output to 0. Each is a fire-and-forget caput; the shaker/camera
        status widgets pick up the state change via their own PV
        monitors."""
        actions = [
            ("32id:TXMOptics:AllStop",     1, "motors"),
            ("32idbShaker:shaker:run",     0, "condenser shaker"),
            ("32idbSP1:cam1:Acquire",      0, "camera"),
            ("32idbSoft:PLC1:ao1",         0, "He PLC AO1"),
            ("32idbTXM:uniblitz:control",  0, "uniblitz shutter"),
            # Fire the .PROC of the B-shutter Close record — same
            # action the "Close" button on the shutter card issues.
            ("32idb:rshtrB:Close.PROC",    1, "B-station shutter"),
        ]
        for pv, val, label in actions:
            print(f"[ALLSTOP] {label}: caput {pv} {val}")
            caput_bg(pv, val)

    def _on_preset_clicked(self, btn):
        """Track Nano/Micro regime from the preset actions and persist
        it to ~/.bl_gui/regime.txt so it survives restarts and can be
        read by other tools. Detected by matching the well-known
        TXMOptics all-in / all-out PVs — a user-edited preset that no
        longer contains either leaves the state alone."""
        action = (getattr(btn, 'action', '') or '')
        if 'MoveAllIn' in action:
            new = "nano"
        elif 'MoveAllOut' in action:
            new = "micro"
        else:
            return
        was_nano = self._nano_mode
        self._nano_mode = (new == "nano")
        if was_nano != self._nano_mode:
            print(f"[PRESET] regime -> {new.upper()}")
        try:
            self._regime.write(new)
        except Exception as e:
            print(f"[PRESET] regime.write failed: {e}")

    def _refresh_regime(self):
        """Re-read regime from the persistent file before any decision
        that depends on it. Cheap (one fs read) and catches any change
        made by another tool since the last time we looked."""
        new = self._regime.is_nano()
        if new != self._nano_mode:
            self._nano_mode = new
            print(f"[REGIME] refreshed from file -> "
                  f"{'NANO' if new else 'MICRO'}")

    def _on_set_energy(self, *_signal_args, e_keV=None):
        """Go button in the Energy panel. If the EPICS calibration-file PVs
        (EnergyCalibrationFileOne / Two) are both blank, use the local ZP
        calibration table (~/.bl_gui/bl32id_zp_calibration.json) to drive
        the ZP X/Y/Z motors; otherwise let the IOC handle it normally via
        EnergySet. The mono move is triggered in both cases."""
        self._refresh_regime()
        # Simple rule: Use Calib YES → bl_gui's table is the authority for
        # motor positions; direct-move the motors. Use Calib NO → leave
        # motors alone. EPICS cal-file PVs are IGNORED here (only the
        # Generate Cal Files button touches them).
        use_cal_on = False
        for slot in self._pv_fields.values():
            f = slot.get("energy_usecalib")
            if f is not None and hasattr(f, "_is_open"):
                use_cal_on = bool(f._is_open); break
        print(f"[ENERGY] use_cal_on={use_cal_on}")
        if use_cal_on:
            self._move_motors_from_plugin(e_keV=e_keV)
            # Also refresh the EPICS cal files from the SAME JSON. Without
            # this, EnergySet=1 (below) makes the IOC re-apply whatever
            # was in EnergyCalibrationFileOne/Two from an earlier click,
            # overwriting the QG/X/Y/Z values we just direct-caput.
            self._apply_zp_calib_from_plugin(e_keV=e_keV)
        caput_bg("32id:TXMOptics:EnergySet", 1)

    def _on_element_move(self, cmb):
        """Element-combo → set energy SP to the selected edge, trigger
        the same handler the Go button uses (so Use Calibration is
        honored end-to-end), then poll EnergyBusy and fire QGMax once
        the mono has finished moving. Nothing happens if the picked
        energy falls outside the enforced 6.5-12 keV mono range."""
        kev = cmb.currentData()
        if kev is None:
            return
        try:
            kev = float(kev)
        except (TypeError, ValueError):
            print(f"[ELEM] bad energy value: {cmb.currentData()!r}")
            return
        if not (6.5 <= kev <= 12.0):
            print(f"[ELEM] {cmb.currentText()!r} = {kev} keV outside "
                  f"6.5-12 keV mono range, aborting")
            return
        label = cmb.currentText().split()[0]
        print(f"[ELEM] moving to {label} at {kev:.3f} keV")
        # 1) Push the new SP. The Energy PV is monitored, so both the
        #    User Mode and Expert Mode SP fields will echo the value on
        #    the next callback — no need to touch either widget directly.
        caput_bg("32id:TXMOptics:Energy", f"{kev:.3f}")
        # 2) Give the SP caput a beat to reach the IOC before EnergySet.
        #    The motor targets use `kev` directly, not the SP widget text,
        #    which may not have been refreshed by the monitor yet.
        QtCore.QTimer.singleShot(400, lambda k=kev: self._on_set_energy(e_keV=k))
        # 3) Kick off the wait-for-done poller. It also self-arms with
        #    a "must first see busy=1" latch so a stale busy=0 reading
        #    right after the caput doesn't fire QGMax prematurely.
        self._start_qgmax_after_energy()

    def _start_qgmax_after_energy(self):
        """Poll 32id:TXMOptics:EnergyBusy at 500 ms; once we've observed
        the busy=1 transition (meaning the move has actually started)
        and it later returns to 0, trigger a QGMax cycle via
        qgmax_trigger. Times out silently after 180 s to keep a stalled
        move from leaving a zombie timer."""
        pve = getattr(self, "_pve", None)
        if pve is None:
            print("[ELEM] PV engine not ready, cannot wait for energy move")
            return
        if not hasattr(self, "_energy_wait_timer"):
            self._energy_wait_timer = QtCore.QTimer(self)
            self._energy_wait_timer.setInterval(500)
        # Reset per-run state before (re)starting.
        try:
            self._energy_wait_timer.timeout.disconnect()
        except TypeError:
            pass
        self._energy_wait_timer.stop()
        import time as _time
        state = {"start": _time.time(), "saw_busy": False}
        busy_pv = "32id:TXMOptics:EnergyBusy"
        # Read the monitor cache in the tick: a synchronous pve.get() here
        # blocked the GUI thread every 500 ms when the IOC was slow/down.
        pve.monitor_async([busy_pv])

        def _tick():
            elapsed = _time.time() - state["start"]
            if elapsed > 180.0:
                print(f"[ELEM] timeout ({elapsed:.0f}s) waiting for "
                      f"EnergyBusy → 0; skipping QGMax")
                self._energy_wait_timer.stop()
                return
            raw = pve.cached(busy_pv)
            if raw is None:
                return
            # EnergyBusy is a busy record: 1/"Busy" while active, 0/"Done"
            # otherwise. Accept either int-like or the enum-string form.
            try:
                v = float(raw)
                busy = v != 0.0
            except (ValueError, TypeError):
                busy = str(raw).strip().lower() in (
                    "busy", "yes", "true", "on", "1")
            if busy:
                state["saw_busy"] = True
                return
            if not state["saw_busy"]:
                # Haven't observed a start yet — either the caput hasn't
                # landed or the move was a no-op. Give the caput a bit
                # more time before giving up on the "start" gate.
                if elapsed > 8.0:
                    print(f"[ELEM] no EnergyBusy=1 seen after {elapsed:.0f}s; "
                          f"assuming a no-op move — firing QGMax anyway")
                    self._energy_wait_timer.stop()
                    _fire_qgmax()
                return
            # Done: busy went 0 after having been 1. Fire QGMax.
            print(f"[ELEM] EnergyBusy=0 after {elapsed:.1f}s → triggering QGMax")
            self._energy_wait_timer.stop()
            _fire_qgmax()

        def _fire_qgmax():
            try:
                from .beamlines.bl32id import qgmax_trigger
                ts = qgmax_trigger.trigger()
                print(f"[ELEM] qgmax request written (ts={ts:.1f})")
            except Exception as e:
                print(f"[ELEM] qgmax trigger failed: {e}")

        self._energy_wait_timer.timeout.connect(_tick)
        self._energy_wait_timer.start()

    _CAL_FILE_DIR = "/home/beams/USERTXM/epics/synApps/support/txmoptics/iocBoot/iocTXMOptics"

    def _on_harmonic_toggled(self, on):
        # Lazy-instantiate the background worker on first toggle so we
        # don't spin up a timer for users who never use this feature.
        if not hasattr(self, "_harmonic"):
            from .beamlines.bl32id.harmonic_correction import HarmonicCorrection
            self._harmonic = HarmonicCorrection(
                # Read the persistent file each tick — matches whatever
                # tool last set the regime, not just bl_gui's in-memory
                # copy.
                is_nano=self._regime.is_nano,
                parent=self,
            )
        self._harmonic.set_enabled(on)
        # Keep every mirror button (both tabs) in sync visually.
        for b in self._live_buttons("_harmonic_buttons"):
            if b.isChecked() != on:
                b.blockSignals(True); b.setChecked(on); b.blockSignals(False)
            self._style_harmonic_button(b, on=on)

    def _style_harmonic_button(self, btn, on):
        if on:
            btn.setText("Harmonic Corr… ON")
            btn.setStyleSheet(
                "background:#27ae60;color:#fff;font-weight:bold;font-size:10pt;"
                "border:1px solid #2ecc71;border-radius:3px;")
            btn.setToolTip("Every 5 s (Nano only): if the frame is bright and "
                           "shows a central hot spot, nudge QG V (32idQG:m1).")
        else:
            btn.setText("Harmonic Correction")
            btn.setStyleSheet(
                "background:#2d2d2d;color:#e0e0e0;font-size:10pt;"
                "border:1px solid #404040;border-radius:3px;")
            btn.setToolTip("Enable a 5-s background loop that nudges QG V away "
                           "from central bright spots in Nano mode.")

    def _trigger_qgmax(self):
        """Fire a one-shot QGMax optimization by writing pystream's request
        file. The pystream QGMax background watcher polls that file twice
        a second and runs one optimization cycle."""
        if getattr(self, "_qgmax_running", False):
            print("[QGMAX] cycle already running — ignoring trigger")
            return
        try:
            from .beamlines.bl32id import qgmax_trigger
            ts = qgmax_trigger.trigger()
            # Reflect state immediately — don't wait for the next poll tick.
            self._qgmax_running = True
            for b in self._live_buttons("_qgmax_buttons"):
                self._style_qgmax_button(b, running=True)
            self.statusBar().showMessage(
                f"QGMax trigger sent (ts={ts:.1f}) — optimization running…", 4000)
            print(f"[QGMAX] trigger ts={ts}")
        except Exception as e:
            print(f"[QGMAX] trigger failed: {e}")
            QtWidgets.QMessageBox.warning(self, "QGMax",
                f"Could not write the trigger file:\n{e}")

    def _style_qgmax_button(self, btn, running):
        if running:
            btn.setText("QGMax… running")
            btn.setStyleSheet(
                "background:#f39c12;color:#000;font-weight:bold;font-size:10pt;"
                "border:1px solid #f1c40f;border-radius:3px;")
            btn.setToolTip("QGMax is running — wait until it finishes.")
            btn.setEnabled(False)
        else:
            btn.setText("QGMax")
            btn.setStyleSheet(
                "background:#8e44ad;color:#fff;font-weight:bold;font-size:10pt;"
                "border:1px solid #9b59b6;border-radius:3px;")
            btn.setToolTip(
                "Trigger a single QGMax image-mean optimization cycle "
                "(pystream must be running).")
            btn.setEnabled(True)

    def _poll_qgmax_status(self):
        from .beamlines.bl32id import qgmax_trigger
        st = qgmax_trigger.read_status()
        running = bool(st and st.get("running"))
        if running != getattr(self, "_qgmax_running", False):
            self._qgmax_running = running
            for b in self._live_buttons("_qgmax_buttons"):
                self._style_qgmax_button(b, running=running)
            if not running:
                self.statusBar().showMessage("QGMax: done.", 3000)

    # Energy range guard (keV) enforced by the GUI on the Energy SP field.
    _ENERGY_MIN_KEV = 6.5
    _ENERGY_MAX_KEV = 12.0

    def _on_energy_sp_return(self, sp_field):
        """Validate Energy SP against [6.5, 12] keV before caput. On
        out-of-range, clamp the text back to the last valid value and
        pop a warning — no caput happens."""
        txt = sp_field._inner.text().strip()
        try:
            val = float(txt)
        except ValueError:
            QtWidgets.QMessageBox.warning(
                self, "Energy invalid", f"{txt!r} is not a number.")
            return
        if val < self._ENERGY_MIN_KEV or val > self._ENERGY_MAX_KEV:
            QtWidgets.QMessageBox.warning(
                self, "Energy out of range",
                f"Energy must be between {self._ENERGY_MIN_KEV} and "
                f"{self._ENERGY_MAX_KEV} keV (you entered {val}).")
            return
        # Normal PVField caput path (same as _on_sp_return does).
        print(f"[SP] {sp_field.field_id}: caput {sp_field.pv} {txt!r}")
        caput_bg(sp_field.pv, txt)

    def _energy_sp_kev(self):
        """Current Energy SP (keV) from the panel widget, or None."""
        for slot in self._pv_fields.values():
            f = slot.get("energy_sp")
            if f is not None:
                try:
                    return float(f._inner.text())
                except (ValueError, AttributeError):
                    print("[ENERGY] energy setpoint not numeric; aborting")
                    return None
        print("[ENERGY] no energy_sp widget found")
        return None

    def _move_motors_from_plugin(self, *_signal_args, e_keV=None):
        """Linear-interpolate X/Y/Z/QG-V/QG-H at the current Energy SP
        from the ZP calibration table and caput the positions to each
        motor. Used when the EPICS cal-file PVs are empty: bl_gui acts
        as the calibration authority instead of the IOC.

        The compute+caput core lives in ``bl_gui.headless.calib`` so
        the CLI and the AI agent share it. This method stays thin: it
        reads the widget SP, refreshes the regime, delegates, then
        prints one line per motor in the historical ``[ENERGY]``
        format so anything grepping the log keeps working."""
        self._refresh_regime()
        if e_keV is None:
            e_keV = self._energy_sp_kev()
            if e_keV is None:
                return

        from .headless.calib import move_motors_to_energy
        # ``_nano_mode`` is refreshed above; when False (micro), the
        # helper will skip ZP X/Y motors identically to the previous
        # inline logic. Passing respect_regime=True is what preserves
        # that behaviour — the helper reads regime.is_nano() itself.
        rows = move_motors_to_energy(e_keV, dry_run=False,
                                     respect_regime=True)

        for r in rows:
            name, pv = r["label"], r["pv"]
            if r["status"] == "skip":
                # Match legacy phrasing so log-scrapers keep matching.
                if "MICRO" in r["reason"]:
                    print(f"[ENERGY] {name}: skipping "
                          f"(MICRO regime — ZP X/Y frozen)")
                elif "Include=off" in r["reason"]:
                    print(f"[ENERGY] {name}: skipping (Include=off)")
                else:
                    print(f"[ENERGY] {name}: skipping ({r['reason']})")
            elif r["status"] == "error":
                print(f"[ENERGY] {name}: {r['reason']}, skipping")
            elif r["status"] == "ok":
                print(f"[ENERGY] {name} @ {e_keV:g} keV -> {r['target']:.6f}  "
                      f"caput {pv} OK")
            elif r["status"] == "caput_failed":
                print(f"[ENERGY] {name} caput {pv} FAILED "
                      f"(target={r['target']:.6f})")
            else:
                print(f"[ENERGY] {name} status={r['status']} "
                      f"target={r['target']}  reason={r['reason']}")

    def _on_cal_range_changed(self, value):
        """Persist the ± energy range into the calibration config JSON as
        soon as it changes, so Go / Generate Cal Files always see the
        current value."""
        from .beamlines.bl32id import xanes_calib
        try:
            cfg = xanes_calib.load_config()
            cfg["range_keV"] = float(value)
            xanes_calib.save_config(cfg)
        except Exception as e:
            print(f"[ENERGY] failed to persist range_keV: {e}")

    def _apply_zp_calib_from_plugin(self, *_signal_args, e_keV=None):
        """Auto-generate two EPICS cal files at E_target ± range (range
        comes from the ZP calibration tab). Each file holds X/Y/Z motor
        positions INTERPOLATED from the local calibration table at that
        energy."""
        self._refresh_regime()
        if e_keV is None:
            e_keV = self._energy_sp_kev()
            if e_keV is None:
                return

        from .beamlines.bl32id import xanes_calib
        cfg = xanes_calib.load_config()
        pts = [p for p in (cfg.get("points") or []) if p and p[0] is not None]
        motors = cfg.get("motors") or []
        try:
            range_keV = float(cfg.get("range_keV", xanes_calib.DEFAULT_RANGE_KEV))
        except (TypeError, ValueError):
            range_keV = xanes_calib.DEFAULT_RANGE_KEV
        if len(pts) < 2:
            print(f"[ENERGY] only {len(pts)} cal point(s) — need ≥2; aborting")
            return

        def _interp_at(col_idx, e_eV_target):
            return _polyfit_interp(pts, col_idx, e_eV_target)

        e_lo_keV = e_keV - range_keV
        e_hi_keV = e_keV + range_keV
        # Build (pv, col, label) triplets for every motor the user has
        # flagged Include=true in the calibration tab. Column is
        # motors index + 1 (column 0 is Energy).
        axis_pvs = []
        for i, m in enumerate(motors):
            if not m.get("include", True):
                continue
            pv = (m.get("pv") or "").strip()
            if not pv:
                continue
            axis_pvs.append((pv, i + 1, m.get("label", f"m{i+1}")))
        # Micro-regime auto-skip: drop motors whose label looks like
        # "ZP X" or "ZP Y" so the parked transverse position stays
        # put. Applies to both the cal-file rows and the direct-caput
        # block below.
        if not self._nano_mode:
            before = len(axis_pvs)
            axis_pvs = [(pv, col, lbl) for pv, col, lbl in axis_pvs
                        if not (("zp x" in lbl.lower())
                                or ("zp y" in lbl.lower()))]
            skipped = before - len(axis_pvs)
            print(f"[ENERGY] MICRO regime — cal files & direct move: "
                  f"skipping {skipped} ZP X/Y motor(s), "
                  f"{len(axis_pvs)} motors remain")

        # Directory the TXMOptics IOC reads cal files from: calibration
        # JSON "cal_file_dir" > $BL_GUI_CAL_FILE_DIR > 32-ID default.
        cal_dir = (cfg.get("cal_file_dir")
                   or os.environ.get("BL_GUI_CAL_FILE_DIR")
                   or self._CAL_FILE_DIR)
        if not os.path.isdir(cal_dir):
            print(f"[ENERGY] cal dir {cal_dir!r} does not exist — aborting")
            return

        def _name(e_keV_val):
            s = f"{e_keV_val:g}".replace(".", "p")
            return f"Energy_{s}keV.txt"

        filenames = []
        for e_target_keV in (e_lo_keV, e_hi_keV):
            e_target_eV = e_target_keV * 1000.0
            fname = _name(e_target_keV)
            fpath = os.path.join(cal_dir, fname)
            try:
                # temp + rename: the IOC may open the file at any moment
                # and must never see a half-written one.
                tmp = fpath + ".tmp"
                with open(tmp, "w") as f:
                    f.write(f"energy {e_target_keV:g}\n")
                    for pv_name, col, _lbl in axis_pvs:
                        if not pv_name: continue
                        v = _interp_at(col, e_target_eV)
                        if v is None: continue
                        f.write(f"{pv_name} {v:.6f}\n")
                    f.flush(); os.fsync(f.fileno())
                os.replace(tmp, fpath)
                print(f"[ENERGY] wrote {fpath} (E={e_target_keV:g} keV)")
                filenames.append(fname)
            except Exception as ex:
                print(f"[ENERGY] failed to write {fpath}: {ex}")
                return

        # EnergyCalibrationFile* are 40-char stringout records — a full
        # path gets silently truncated. Store ONLY the filename in the PV
        # and rely on the IOC (CWD = iocBoot/iocTXMOptics, or patched to
        # prepend the cal dir) to open it. Sync-caput to avoid the race
        # where EnergySet fires before the PV update lands.
        for pv_name, fname in (
                ("32id:TXMOptics:EnergyCalibrationFileOne", filenames[0]),
                ("32id:TXMOptics:EnergyCalibrationFileTwo", filenames[1])):
            try:
                r = subprocess.run(["caput", pv_name, fname],
                                   capture_output=True, timeout=3.0, text=True)
                if r.returncode != 0:
                    print(f"[ENERGY] caput {pv_name} rc={r.returncode} "
                          f"stderr={r.stderr.strip()!r}")
            except Exception as ex:
                print(f"[ENERGY] caput {pv_name} EXC: {ex}")
        for slot in self._pv_fields.values():
            for fid, fname in (("energy_calfile1", filenames[0]),
                               ("energy_calfile2", filenames[1])):
                f = slot.get(fid)
                if f is not None and hasattr(f, "_inner"):
                    try: f._inner.setText(fname)
                    except Exception: pass

        # Also move the motors directly from bl_gui, using our own
        # interpolation at the TARGET energy. This makes bl_gui
        # self-sufficient: even if the IOC's cal-file interpolation fails
        # or runs late, the motors still land at the right positions. The
        # IOC's later re-application (via EnergySet) will write the same
        # values — idempotent.
        e_target_eV = e_keV * 1000.0
        for pv_name, col, lbl in axis_pvs:
            if not pv_name: continue
            v = _interp_at(col, e_target_eV)
            if v is None: continue
            print(f"[ENERGY] direct move {lbl} ({pv_name}) -> {v:.6f}")
            caput_bg(pv_name, float(v))

    def _live_shaker_sync_widgets(self):
        from PyQt5 import sip
        self._shaker_sync_widgets = [
            (c, s) for c, s in self._shaker_sync_widgets
            if not sip.isdeleted(c) and not sip.isdeleted(s)]
        return self._shaker_sync_widgets

    def _live_buttons(self, attr):
        """Prune deleted widgets from a per-tab mirror-button list
        (``_qgmax_buttons`` / ``_harmonic_buttons``). Touching a button
        whose panel was deleted raises RuntimeError inside a timer slot."""
        from PyQt5 import sip
        live = [b for b in getattr(self, attr, []) if not sip.isdeleted(b)]
        setattr(self, attr, live)
        return live

    def _set_shaker_sync(self, enabled=None, cycles=None):
        """Update the auto-follow settings and mirror them onto every
        Shaker panel (one per tab)."""
        if enabled is not None:
            self._shaker_sync["enabled"] = bool(enabled)
        if cycles is not None:
            self._shaker_sync["cycles"] = int(cycles)
        # Ticking Auto / new cycles: apply now with the current exposure.
        self._shaker_last_put = None
        if self._shaker_sync["enabled"] and getattr(self, "_cam_exposure_last", None):
            self._shaker_follow_exposure(self._cam_exposure_last, "Auto on")
        for chk, spin in self._live_shaker_sync_widgets():
            for w, v, setter in ((chk, self._shaker_sync["enabled"], chk.setChecked),
                                 (spin, self._shaker_sync["cycles"], spin.setValue)):
                w.blockSignals(True); setter(v); w.blockSignals(False)

    def _on_exposure_committed(self, text):
        """Exposure was typed into the camera panel."""
        self._shaker_follow_exposure(text, "typed")

    def _shaker_follow_exposure(self, text, source="camera"):
        """Set the shaker frequency to cycles / exposure (if Auto is on).
        Called for typed exposures and for every change of the camera's
        AcquireTime_RBV; an unchanged frequency is not written again."""
        if not self._shaker_sync.get("enabled"):
            return
        try:
            exposure = float(text)
        except (TypeError, ValueError):
            return
        if exposure <= 0:
            return
        freq_pv = next((s["shaker_freq"].pv for s in self._pv_fields.values()
                        if s.get("shaker_freq") is not None and s["shaker_freq"].pv), None)
        if not freq_pv:
            return
        cycles = self._shaker_sync.get("cycles", 1)
        hz, used = _shaker_auto_freq(exposure, cycles)
        freq = f"{hz:.6g}"
        if (freq_pv, freq) == getattr(self, "_shaker_last_put", None):
            return
        self._shaker_last_put = (freq_pv, freq)
        note = "" if used == cycles else (
            f" (capped at {_SHAKER_AUTO_MAX_HZ:g} Hz: "
            + (f"{used} cycle(s))" if used else "under 1 cycle per exposure)"))
        print(f"[SHAKER] {source} exposure {exposure:g} s x {cycles} cycle(s) -> "
              f"caput {freq_pv} {freq} Hz{note}")
        caput_bg(freq_pv, freq)

    def _apply_cam_binning(self):
        """Direct copy of pystream's DetectorControlDialog._apply_binning:
        subprocess caput -c in a fixed order. Widget values are read here
        on the GUI thread; the caput/caget sequence runs on a worker
        thread so a down camera IOC can't freeze the window (up to ~60 s
        of timeouts otherwise).

        Every tab (User Mode, Expert Mode, …) builds its own Camera
        panel with its own cam_binx/cam_biny fields, so we identify
        the panel that actually fired the event via self.sender()
        instead of blindly grabbing the first matching slot (which
        would always be the User Mode panel).
        """
        import time as _time
        prefix = None

        # Which panel fired? sender() is the QLineEdit whose Enter was pressed.
        # Match it against each slot's cam_binx/cam_biny _inner to find the
        # right slot; fall back to first match if called programmatically.
        sender = self.sender()
        binx = biny = None
        for slot in self._pv_fields.values():
            if "cam_binx" not in slot or "cam_biny" not in slot:
                continue
            if sender is None or (
                slot["cam_binx"]._inner is sender or
                slot["cam_biny"]._inner is sender
            ):
                try:
                    binx = int(slot["cam_binx"]._inner.text() or "1")
                    biny = int(slot["cam_biny"]._inner.text() or "1")
                except ValueError:
                    print("[BIN] non-integer in Bin X / Bin Y — aborting")
                    return
                # Camera prefix from the field's own PV ("<P>:BinX"), so a
                # layout pointing the Camera panel at another detector
                # bins that detector, not 32-ID's.
                bx_pv = getattr(slot["cam_binx"], "pv", "") or ""
                if bx_pv.endswith(":BinX"):
                    prefix = bx_pv[:-len(":BinX")]
                break
        if binx is None:
            print("[BIN] cam_binx / cam_biny fields not found in _pv_fields")
            return
        if not prefix:
            print("[BIN] cannot derive camera prefix from the Bin X PV — aborting")
            return
        import threading
        threading.Thread(target=self._apply_cam_binning_worker,
                         args=(prefix, binx, biny), daemon=True,
                         name="cam-binning").start()

    @staticmethod
    def _apply_cam_binning_worker(prefix, binx, biny):
        import time as _time

        def caput_c(pv, val):
            try:
                r = subprocess.run(
                    ["caput", "-c", pv, str(val)],
                    capture_output=True, text=True, timeout=10,
                )
            except subprocess.TimeoutExpired:
                print(f"[BIN] caput -c {pv} {val} TIMEOUT")
                return
            if r.returncode != 0:
                print(f"[BIN] caput -c {pv} {val} FAILED "
                      f"rc={r.returncode} stderr={r.stderr.strip()!r}")

        # 1-2. MinX=0, MinY=0, then BinX, BinY. Blocking, in order.
        for pv, val in [
            (f"{prefix}:MinX", 0),
            (f"{prefix}:MinY", 0),
            (f"{prefix}:BinX", binx),
            (f"{prefix}:BinY", biny),
        ]:
            caput_c(pv, val)

        # 3. Let the driver update MaxSizeX/Y_RBV.
        _time.sleep(0.2)

        # 4. Re-read fresh MaxSizeX/Y_RBV.
        try:
            max_x = int(float(subprocess.run(
                ["caget", "-t", f"{prefix}:MaxSizeX_RBV"],
                capture_output=True, text=True, timeout=2.0,
            ).stdout.strip()))
            max_y = int(float(subprocess.run(
                ["caget", "-t", f"{prefix}:MaxSizeY_RBV"],
                capture_output=True, text=True, timeout=2.0,
            ).stdout.strip()))
        except Exception as e:
            print(f"[BIN] failed to re-read MaxSize after bin: {e}")
            return

        # 5. SizeX/SizeY = new MaxSize (full frame at this binning).
        for pv, val in [
            (f"{prefix}:SizeX", max_x),
            (f"{prefix}:SizeY", max_y),
        ]:
            caput_c(pv, val)

        print(f"[BIN] applied full frame: BinX={binx} BinY={biny}  "
              f"MaxSizeX/Y_RBV → {max_x}×{max_y}  "
              f"SizeX/Y ← {max_x}×{max_y}")


class _PressFlash(QtCore.QObject):
    """App-wide filter that paints a semi-transparent yellow overlay on any
    button for ~200 ms when it's pressed, so the user can see whether a click
    registered even if the GUI then stalls (e.g. an MEDM launch grabbing the
    foreground). An overlay child widget is used instead of a graphics effect
    because many buttons in this app have inline stylesheets that suppress
    QGraphicsColorizeEffect rendering."""
    def eventFilter(self, obj, ev):
        if isinstance(obj, QtWidgets.QAbstractButton):
            t = ev.type()
            if t in (QtCore.QEvent.MouseButtonPress, QtCore.QEvent.KeyPress):
                if t == QtCore.QEvent.KeyPress and ev.key() not in (
                        QtCore.Qt.Key_Space, QtCore.Qt.Key_Return, QtCore.Qt.Key_Enter):
                    return False
                overlay = QtWidgets.QFrame(obj)
                overlay.setObjectName("_pressFlash")
                overlay.setStyleSheet(
                    "#_pressFlash{background-color:rgba(255,234,0,180);"
                    "border:2px solid #ff8800;border-radius:3px;}"
                )
                overlay.setAttribute(QtCore.Qt.WA_TransparentForMouseEvents)
                overlay.setGeometry(0, 0, obj.width(), obj.height())
                overlay.show()
                overlay.raise_()
                QtCore.QTimer.singleShot(200, overlay.deleteLater)
        return False


def main():
    """Command line:
        bl_gui                          # default layout, view-only
        bl_gui edit                     # default layout, edit mode
        bl_gui <file.json>              # load custom layout
        bl_gui <file.json> edit         # custom layout, edit mode
    <file.json> may be an absolute path, a relative path, or the bare name
    of a file that ships with the package (e.g. 'bl32id.json' resolves to
    the one bundled next to layout.json).
    """
    # Wrap stdout so every [TAG] prefix in log lines is coloured. Must
    # run before any other print in this session (including the CONFIG
    # / REGIME / LOAD lines below) so nothing escapes plain.
    from .log_color import install as _install_log_color
    _install_log_color()

    args = sys.argv[1:]
    allow_edit = "edit" in args
    args = [a for a in args if a != "edit"]

    layout_arg = args[0] if args else None
    if layout_arg:
        # Normalise: ensure a .json extension so "MyGui" and "MyGui.json"
        # both resolve to the same file.
        if not layout_arg.endswith(".json"):
            layout_arg_ext = layout_arg + ".json"
        else:
            layout_arg_ext = layout_arg
        # Resolve in this order: absolute, cwd-relative, bundled-with-package,
        # bundled layouts dir, per-user config dir.
        pkg_dir = os.path.dirname(os.path.abspath(_theme_mod.__file__))
        user_dir = os.path.expanduser("~/.bl_gui")
        candidates = [
            layout_arg_ext,
            os.path.join(os.getcwd(), layout_arg_ext),
            os.path.join(pkg_dir, layout_arg_ext),
            os.path.join(pkg_dir, "layouts", layout_arg_ext),
            os.path.join(user_dir, layout_arg_ext),
        ]
        chosen = next((c for c in candidates if os.path.isfile(c)), None)
        if chosen is None:
            # Layout doesn't exist yet — treat it as a NEW layout the
            # user wants to build from scratch. Point the save path at
            # ~/.bl_gui/<name>.json so the first save creates it, and
            # start bl_gui with the bundled defaults so there's a
            # canvas to work on (user can delete panels for a truly
            # blank slate).
            try:
                os.makedirs(user_dir, exist_ok=True)
            except Exception:
                pass
            chosen = os.path.join(user_dir, layout_arg_ext)
            print(f"[CONFIG] new layout '{layout_arg_ext}' — will be "
                  f"created on first save at {chosen}")
            _blank_layout = True
        else:
            _blank_layout = False
        _theme_mod._LAY = os.path.abspath(chosen)
        print(f"[CONFIG] using layout: {_theme_mod._LAY}"
              + ("  (BLANK — no default panels)" if _blank_layout else ""))
    else:
        _blank_layout = False

    # Install a Qt message handler that drops the two noise streams
    # bl_gui can't cleanly fix at source:
    #   * "Could not parse stylesheet of object QPushButton(0x…)" —
    #     from Qt's stylesheet parser being stricter than any browser;
    #     it fires per widget on every re-style, drowning real logs.
    #   * "qt.glx: qglx_findConfig: Failed to finding matching
    #     FBConfig …" — Qt's OpenGL probe. We already force software
    #     OpenGL over remote-X below to sidestep the actual bug, but
    #     the warning line can still fire during startup.
    def _bl_qt_msg_handler(msg_type, context, message):
        if not message:
            return
        if "Could not parse stylesheet" in message:
            return
        if "qglx_findConfig" in message:
            return
        # Fall through — send to stderr like Qt's default handler.
        sys.stderr.write(message + "\n")
    QtCore.qInstallMessageHandler(_bl_qt_msg_handler)

    # HiDPI scaling — makes the GUI adapt to the display DPI so text stays
    # readable when viewing across monitors of very different sizes.
    QtWidgets.QApplication.setAttribute(QtCore.Qt.AA_EnableHighDpiScaling, True)
    QtWidgets.QApplication.setAttribute(QtCore.Qt.AA_UseHighDpiPixmaps, True)
    # Over SSH X-forwarding / NoMachine, Qt's GLX FBConfig probe
    # fails (`qt.glx: qglx_findConfig: Failed to finding matching
    # FBConfig …`) for every widget that needs a native window.
    # When that happens, Qt gives up on embedding the widget as a
    # child X window and promotes it to a top-level X window — the
    # cascade of "Beamline GUI (on host)" panels the user sees on
    # launch. Fixing this at the source: force software OpenGL so
    # Qt never probes GLX in the first place. Also silence the GL
    # env vars that trigger the probe.
    _display = os.environ.get("DISPLAY", "")
    _looks_like_ssh = bool(os.environ.get("SSH_CONNECTION")) or \
                      _display.startswith("localhost:") or \
                      bool(os.environ.get("NXSESSIONID"))
    if _looks_like_ssh:
        QtWidgets.QApplication.setAttribute(QtCore.Qt.AA_UseSoftwareOpenGL, True)
        # Skip GLX integration — Qt XCB will use pure X11 painting
        # instead of trying to allocate GL contexts per widget.
        os.environ.setdefault("QT_XCB_GL_INTEGRATION", "none")
        # Silence the qglx warning stream itself in case anything
        # else still probes.
        os.environ.setdefault("QT_LOGGING_RULES", "qt.glx.warning=false")
        print("[GUI] remote X detected — forcing software OpenGL "
              "and disabling XCB GL integration (fixes qglx cascade)")
    # AA_ShareOpenGLContexts is REQUIRED for QtWebEngine (Web-view /
    # Camera plugin) to import after QApplication is created. But
    # setting it triggers immediate GLX initialisation, which
    # ABORT-crashes on machines without a working OpenGL stack (older
    # beamline hosts, headless setups). Enable it only when both:
    #   - PyQtWebEngine is actually installed (user asked for it), and
    #   - the user hasn't set BL_GUI_NO_WEBENGINE=1 to opt out (escape
    #     hatch for a machine that has PyQtWebEngine but broken GLX).
    _skip_webengine = os.environ.get("BL_GUI_NO_WEBENGINE", "").strip().lower() in (
        "1", "true", "yes")
    # Auto-skip when running over SSH X-forwarding: GLX indirect
    # rendering isn't compatible with QtWebEngine's OpenGL contexts
    # and produces exactly the "Could not initialize GLX / Aborted"
    # crash we're trying to prevent. SSH_CONNECTION is set by sshd on
    # login shells; DISPLAY starting with "localhost:" is the classic
    # X-forwarding sign.
    _display = os.environ.get("DISPLAY", "")
    _looks_like_ssh = bool(os.environ.get("SSH_CONNECTION")) or \
                      _display.startswith("localhost:")
    if _looks_like_ssh and not _skip_webengine:
        _skip_webengine = True
        print("[GUI] SSH X-forwarding detected — auto-skipping "
              "QtWebEngine to avoid GLX init crash. "
              "Set BL_GUI_NO_WEBENGINE=0 to override.")
    _webengine_ok = False
    if not _skip_webengine:
        try:
            import PyQt5.QtWebEngineWidgets  # noqa: F401
            _webengine_ok = True
        except Exception:
            _webengine_ok = False
    if _webengine_ok:
        QtWidgets.QApplication.setAttribute(QtCore.Qt.AA_ShareOpenGLContexts, True)
        print("[GUI] QtWebEngine enabled (AA_ShareOpenGLContexts set)")
    else:
        print("[GUI] QtWebEngine disabled — Web-view plugin will show an "
              "install/opt-in hint. Set BL_GUI_NO_WEBENGINE=1 to force off.")

    app = QtWidgets.QApplication(sys.argv); app.setApplicationName("Beamline GUI")
    # App-wide UI font — DejaVu Sans is the crispest readable sans on APS
    # workstations. Liberation Sans / Noto Sans as fallbacks.
    _ui_font = QtGui.QFont("DejaVu Sans", 9)
    _ui_font.setStyleStrategy(QtGui.QFont.PreferAntialias)
    _ui_font.setStyleHint(QtGui.QFont.SansSerif)
    app.setFont(_ui_font)
    _press_flash = _PressFlash(app); app.installEventFilter(_press_flash)
    w = Win(allow_edit=allow_edit, blank=_blank_layout); w.show()
    app.aboutToQuit.connect(w.close)
    sys.exit(app.exec_())
