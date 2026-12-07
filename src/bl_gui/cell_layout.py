"""Grid-cell placement of buttons inside a panel (edit mode).

Any top-level item of a panel that is, or contains, a button can be
dropped on any cell of the panel's grid — including empty cells and one
new row / column past the current edge. Panels whose layout is a form
or box layout are converted to an equivalent QGridLayout the first time
a button is dragged in them; untouched panels keep their original
layout.

Positions persist in the layout JSON as::

    "_cells": {panel_key: {item_id: [row, col, rowspan, colspan], ...}}

Item ids are stable across save / load:
  cfg:<i>     i-th saved CfgButton of the panel (panel.custom_buttons)
  f:<fid>     PV field widget (PVField / ValveField / ToggleField)
  l:<fid>     the label paired with field <fid>
  w:<fid>     a wrapper widget holding field <fid>
  b:<id>      a plain button carrying the "_bl_gui_id" property
  t:<text>    any other button, by its text at first sight
  n:<k>       anything else, by order in the default layout
"""
from PyQt5 import QtCore, QtWidgets

from .motor import MC

_ID_PROP = "_bl_cell_id"


# ── what can move ───────────────────────────────────────────────────────

def _has_button(w):
    return isinstance(w, QtWidgets.QAbstractButton) or bool(
        w.findChildren(QtWidgets.QAbstractButton))


def is_movable(panel, w):
    """True for a top-level panel item that is, or contains, a button.
    Motor cards have their own drag (between panels) and are excluded."""
    return (w is not None and not isinstance(w, MC) and _has_button(w)
            and not w.property("_bl_gui_always_enabled"))


def _panel_level_layouts(panel):
    """panel.layout() plus nested *layouts* (not widget-owned layouts)."""
    out = []

    def walk(lay):
        out.append(lay)
        for i in range(lay.count()):
            sub = lay.itemAt(i).layout()
            if sub is not None:
                walk(sub)
    if panel.layout() is not None:
        walk(panel.layout())
    return out


def movable_item(panel, obj):
    """The movable top-level item that `obj` belongs to, or None."""
    lays = _panel_level_layouts(panel)
    w = obj
    while w is not None and w is not panel:
        if isinstance(w, MC):
            return None
        if any(l.indexOf(w) >= 0 for l in lays):
            return w if is_movable(panel, w) else None
        w = w.parentWidget()
    return None


# ── form / box → grid conversion ────────────────────────────────────────

def _flatten(item, horizontal, spread):
    """Items of a nested box layout running along the cross axis are
    spread over cells (the layout is recorded in `spread`); anything
    else occupies one cell as-is."""
    lay = item.layout()
    if isinstance(lay, QtWidgets.QBoxLayout):
        lay_h = lay.direction() in (QtWidgets.QBoxLayout.LeftToRight,
                                    QtWidgets.QBoxLayout.RightToLeft)
        if lay_h == horizontal:
            spread.append(lay)
            return [lay.itemAt(i) for i in range(lay.count())]
    return [item]


def _drain(lay):
    """Take every item out of `lay` (not recursive: nested layouts that
    stay whole keep their own items)."""
    while lay.count():
        lay.takeAt(0)


def convert_to_grid(panel):
    """Return the panel's QGridLayout, converting a form / box top layout
    into an equivalent grid first. Returns None if there is no layout."""
    lay = panel.layout()
    if lay is None or isinstance(lay, QtWidgets.QGridLayout):
        return lay
    placed = []   # (QLayoutItem, row, col, rowspan, colspan)
    spread = []   # nested box layouts whose items get their own cells
    if isinstance(lay, QtWidgets.QFormLayout):
        # Each row: (spanning?, label item or None, [field items]).
        # Label → column 0, field items → columns 1.. ; a spanning row
        # starts at column 0. The last item of a row fills to the right.
        rows = []
        for r in range(lay.rowCount()):
            span = lay.itemAt(r, QtWidgets.QFormLayout.SpanningRole)
            if span is not None:
                rows.append((True, None, _flatten(span, True, spread)))
                continue
            lab = lay.itemAt(r, QtWidgets.QFormLayout.LabelRole)
            fld = lay.itemAt(r, QtWidgets.QFormLayout.FieldRole)
            rows.append((False, lab, _flatten(fld, True, spread) if fld is not None else []))
        ncols = max([len(f) if spanning else 1 + len(f)
                     for spanning, _lab, f in rows] + [2])
        for r, (spanning, lab, fields) in enumerate(rows):
            if lab is not None:
                placed.append((lab, r, 0, 1, 1))
            c = 0 if spanning else 1
            for j, it in enumerate(fields):
                last = j == len(fields) - 1
                placed.append((it, r, c, 1, (ncols - c) if last else 1))
                c += 1
    elif isinstance(lay, QtWidgets.QBoxLayout):
        horizontal = lay.direction() in (QtWidgets.QBoxLayout.LeftToRight,
                                         QtWidgets.QBoxLayout.RightToLeft)
        groups = [_flatten(lay.itemAt(i), not horizontal, spread)
                  for i in range(lay.count())]
        n = max([len(g) for g in groups] + [1])
        for i, g in enumerate(groups):
            for j, it in enumerate(g):
                fill = (n - j) if j == len(g) - 1 else 1
                if horizontal:
                    placed.append((it, j, i, fill, 1))
                else:
                    placed.append((it, i, j, 1, fill))
    else:
        return None
    grid = QtWidgets.QGridLayout()
    m = lay.contentsMargins()
    grid.setContentsMargins(m.left(), m.top(), m.right(), m.bottom())
    sp = lay.spacing()
    grid.setSpacing(sp if sp >= 0 else 4)
    keep = [(it.widget(), it.spacerItem(), it.layout(), it.alignment(), r, c, rs, cs)
            for it, r, c, rs, cs in placed]
    for sub in spread:
        _drain(sub)
    _drain(lay)
    for _w, _sp, sub, *_rest in keep:
        if sub is not None:
            sub.setParent(None)   # survive the old layout's deletion
    QtWidgets.QWidget().setLayout(lay)   # detach and discard the old layout
    panel.setLayout(grid)
    for w, spacer, sub, align, r, c, rs, cs in keep:
        if w is not None:
            grid.addWidget(w, r, c, rs, cs, align)
        elif spacer is not None:
            grid.addItem(QtWidgets.QSpacerItem(
                spacer.sizeHint().width(), spacer.sizeHint().height(),
                spacer.sizePolicy().horizontalPolicy(),
                spacer.sizePolicy().verticalPolicy()), r, c, rs, cs)
        elif sub is not None:
            grid.addLayout(sub, r, c, rs, cs, align)
    if isinstance(lay, QtWidgets.QFormLayout):
        # A form keeps rows at their natural height; a grid spreads spare
        # height over every row. An expanding bottom spacer restores the
        # form look (spacers never block a drop).
        grid.addItem(QtWidgets.QSpacerItem(
            0, 0, QtWidgets.QSizePolicy.Minimum,
            QtWidgets.QSizePolicy.Expanding), grid.rowCount(), 0)
    ensure_ids(panel, grid)
    return grid


# ── ids ─────────────────────────────────────────────────────────────────

def _grid_widgets(grid):
    """[(widget, (r, c, rs, cs))] in row-major order."""
    out = []
    for i in range(grid.count()):
        w = grid.itemAt(i).widget()
        if w is not None:
            out.append((w, tuple(grid.getItemPosition(i))))
    out.sort(key=lambda t: (t[1][0], t[1][1]))
    return out


def ensure_ids(panel, grid):
    """Give every widget of the grid a stable id (stored as a property,
    except CfgButtons whose id is their live index)."""
    from .widgets import CfgButton
    items = _grid_widgets(grid)
    at = {(r, c): w for w, (r, c, _rs, _cs) in items}
    taken = {w.property(_ID_PROP) for w, _ in items if w.property(_ID_PROP)}
    ordinal = 0
    for w, (r, c, _rs, cs) in items:
        if isinstance(w, CfgButton) or w.property(_ID_PROP):
            continue
        fid = getattr(w, "field_id", None)
        if fid:
            base = f"f:{fid}"
        elif w.property("_bl_gui_id"):
            base = f"b:{w.property('_bl_gui_id')}"
        elif isinstance(w, QtWidgets.QAbstractButton) and w.text():
            base = f"t:{w.text()}"
        else:
            inner = [x for x in w.findChildren(QtWidgets.QWidget)
                     if getattr(x, "field_id", None)]
            right = at.get((r, c + cs))
            if len(inner) == 1:
                base = f"w:{inner[0].field_id}"
            elif isinstance(w, QtWidgets.QLabel) and getattr(right, "field_id", None):
                base = f"l:{right.field_id}"
            else:
                base = f"n:{ordinal}"
                ordinal += 1
        cid, k = base, 2
        while cid in taken:
            cid = f"{base}#{k}"; k += 1
        taken.add(cid)
        w.setProperty(_ID_PROP, cid)


def item_id(panel, w):
    from .widgets import CfgButton
    if isinstance(w, CfgButton):
        for i, b in enumerate(panel.custom_buttons):
            if b is w:
                return f"cfg:{i}"
        return None
    return w.property(_ID_PROP)


def cells_snapshot(panel):
    """{item_id: [r, c, rs, cs]} for every identified widget, or None."""
    grid = panel.layout()
    if not isinstance(grid, QtWidgets.QGridLayout):
        return None
    ensure_ids(panel, grid)
    out = {}
    for w, pos in _grid_widgets(grid):
        cid = item_id(panel, w)
        if cid:
            out[cid] = list(pos)
    return out


def apply_cells(panel, cells):
    """Convert the panel to a grid and put every item listed in `cells`
    at its saved cell. Unlisted items keep their cell, or move to a new
    bottom row if a listed item now sits there."""
    if not isinstance(cells, dict) or not cells:
        return False
    grid = convert_to_grid(panel)
    if grid is None:
        return False
    ensure_ids(panel, grid)
    by_id = {}
    for w, pos in _grid_widgets(grid):
        cid = item_id(panel, w)
        if cid:
            by_id[cid] = (w, pos)
    occupied = set()
    moved = []
    for cid, pos in cells.items():
        hit = by_id.pop(cid, None)
        if hit is None or not isinstance(pos, (list, tuple)) or len(pos) != 4:
            continue
        w = hit[0]
        r, c, rs, cs = (int(v) for v in pos)
        align = grid.itemAt(grid.indexOf(w)).alignment()
        grid.removeWidget(w)
        moved.append((w, r, c, rs, cs, align))
        occupied |= {(rr, cc) for rr in range(r, r + rs) for cc in range(c, c + cs)}
    for w, r, c, rs, cs, align in moved:
        grid.addWidget(w, r, c, rs, cs, align)
    extra_row = grid.rowCount()
    for w, (r, c, rs, cs) in by_id.values():
        cells_here = {(rr, cc) for rr in range(r, r + rs) for cc in range(c, c + cs)}
        if cells_here & occupied:
            align = grid.itemAt(grid.indexOf(w)).alignment()
            grid.removeWidget(w)
            grid.addWidget(w, extra_row, 0, 1, cs, align)
            extra_row += 1
    return True


# ── drop geometry ───────────────────────────────────────────────────────

def _bands(grid, n, horizontal):
    """[(start, end)] pixel extent of each row (or column)."""
    out = []
    for i in range(n):
        r = grid.cellRect(0, i) if horizontal else grid.cellRect(i, 0)
        out.append((r.left(), r.right()) if horizontal else (r.top(), r.bottom()))
    return out


def _index_at(bands, v):
    if not bands:
        return 0
    for i, (a, b) in enumerate(bands):
        if v <= b:
            return i
    return len(bands)            # past the edge → new row / column


def cell_at(grid, gpos):
    """(row, col) under the global position, allowing one past the end."""
    host = grid.parentWidget()
    p = host.mapFromGlobal(gpos)
    rows = _bands(grid, grid.rowCount(), False)
    cols = _bands(grid, grid.columnCount(), True)
    return _index_at(rows, p.y()), _index_at(cols, p.x())


def cell_rect(panel, grid, r, c, rs, cs, size_hint):
    """Rect (panel coords) covering cells r..r+rs-1 × c..c+cs-1. Cells
    past the edge get the dragged item's size."""
    sp = max(0, grid.spacing())
    rows = _bands(grid, grid.rowCount(), False)
    cols = _bands(grid, grid.columnCount(), True)

    def extent(bands, i, n, size):
        if i < len(bands):
            a = bands[i][0]
        elif bands:
            a = bands[-1][1] + sp + (i - len(bands)) * (size + sp)
        else:
            a = 0
        j = i + n - 1
        if j < len(bands):
            b = bands[j][1]
        else:
            b = a + n * size + (n - 1) * sp
        return a, b
    top, bottom = extent(rows, r, rs, size_hint.height())
    left, right = extent(cols, c, cs, size_hint.width())
    host = grid.parentWidget()
    origin = host.mapTo(panel, QtCore.QPoint(0, 0)) if host is not panel \
        else QtCore.QPoint(0, 0)
    return QtCore.QRect(left + origin.x(), top + origin.y(),
                        right - left + 1, bottom - top + 1)


def position_of(grid, w):
    i = grid.indexOf(w)
    return tuple(grid.getItemPosition(i)) if i >= 0 else None


def plan_move(panel, grid, w, r, c):
    """What dropping `w` with its anchor at (r, c) would do:
    ("noop",) | ("move",) | ("swap", other) | ("blocked", reason)."""
    pos = position_of(grid, w)
    if pos is None:
        return ("blocked", "item is not in this panel's grid")
    r0, c0, rs, cs = pos
    if (r, c) == (r0, c0):
        return ("noop",)
    target = {(rr, cc) for rr in range(r, r + rs) for cc in range(c, c + cs)}
    occ = []
    for o, (orow, ocol, ors, ocs) in _grid_widgets(grid):
        if o is w or not o.isVisibleTo(panel):
            continue
        cells = {(rr, cc) for rr in range(orow, orow + ors)
                 for cc in range(ocol, ocol + ocs)}
        if cells & target:
            occ.append((o, (orow, ocol, ors, ocs)))
    if not occ:
        return ("move",)
    if len(occ) == 1:
        o, (orow, ocol, ors, ocs) = occ[0]
        if is_movable(panel, o) and (orow, ocol) == (r, c) and (ors, ocs) == (rs, cs):
            return ("swap", o)
        if not is_movable(panel, o):
            return ("blocked", "cell holds a label / readback that can't move")
    return ("blocked", "target cells are occupied")


def set_position(grid, w, r, c, rs, cs):
    i = grid.indexOf(w)
    align = grid.itemAt(i).alignment() if i >= 0 else QtCore.Qt.Alignment()
    grid.removeWidget(w)
    grid.addWidget(w, r, c, rs, cs, align)


def add_in_free_cell(grid, w, cols=None):
    """Add `w` to the first free cell (row-major) of `grid`."""
    cols = cols or max(1, grid.columnCount())
    used = set()
    for _o, (r, c, rs, cs) in _grid_widgets(grid):
        used |= {(rr, cc) for rr in range(r, r + rs) for cc in range(c, c + cs)}
    r = 0
    while True:
        for c in range(cols):
            if (r, c) not in used:
                grid.addWidget(w, r, c)
                return r, c
        r += 1


def grow_to_fit(panel):
    """Enlarge the panel (never shrink) so its grid fits, e.g. after a
    button was dropped into a new row / column past the edge."""
    lay = panel.layout()
    if lay is None:
        return
    lay.activate()
    need = lay.sizeHint()
    w, h = max(panel.width(), need.width()), max(panel.height(), need.height())
    if (w, h) != (panel.width(), panel.height()):
        panel.resize(w, h)
