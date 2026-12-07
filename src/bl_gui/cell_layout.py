"""Helpers behind the user-drawn tables (table_layout):

* which panel items are "movable" (a button, or a row containing one),
* converting a form / box panel layout into an equivalent QGridLayout,
  used as the starting point when a table is drawn and when a saved
  table is rebuilt on load,
* stable item ids, so a saved table finds its items again:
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
                parts = _flatten(span, True, spread)
                if len(parts) > 1:
                    # Items sharing one full-width form row (e.g. Save |
                    # Load): the table seeding re-measures them, since a
                    # label/field grid can't hold their real widths.
                    for it in parts:
                        if it.widget() is not None:
                            it.widget().setProperty("_bl_form_span", True)
                rows.append((True, None, parts))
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
    if isinstance(lay, QtWidgets.QFormLayout):
        if lay.horizontalSpacing() >= 0:
            grid.setHorizontalSpacing(lay.horizontalSpacing())
        if lay.verticalSpacing() >= 0:
            grid.setVerticalSpacing(lay.verticalSpacing())
    # Form labels keep their natural size like in the form (the form's
    # label alignment does that); everything else keeps its own alignment.
    form_labels = set()
    if isinstance(lay, QtWidgets.QFormLayout):
        for r in range(lay.rowCount()):
            li = lay.itemAt(r, QtWidgets.QFormLayout.LabelRole)
            if li is not None and li.widget() is not None:
                form_labels.add(li.widget())
    label_align = lay.labelAlignment() if isinstance(lay, QtWidgets.QFormLayout) \
        else QtCore.Qt.Alignment()
    keep = [(it.widget(), it.spacerItem(), it.layout(),
             (label_align if it.widget() in form_labels and not int(it.alignment())
              else it.alignment()), r, c, rs, cs)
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
        # A form's label column hugs the labels and the field column takes
        # the spare width; a grid would split it evenly.
        for c in range(1, grid.columnCount()):
            grid.setColumnStretch(c, 1)
        # A form keeps rows at their natural height; a grid spreads spare
        # height over every row. An expanding bottom spacer restores the
        # form look.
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
