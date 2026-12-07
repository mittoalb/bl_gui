"""User-drawn table layout for panels (edit mode).

A panel in table mode lays its items out in a table the user draws:
column and row lines are dragged with the mouse, so cells can have
different sizes, and every item sits exactly in the cells it was given
(an item can span several cells). Nothing is inferred from widget sizes.

Lines are stored as fractions of the panel's content area, so the table
scales when the panel is resized. Persisted in the layout JSON as::

    "_tables": {panel_key: {"cols": [0.25, 0.6], "rows": [0.5],
                            "items": {item_id: [row, col, rowspan, colspan]}}}

Item ids come from cell_layout (field id, label-of-field, CfgButton
index, explicit _bl_gui_id, ...), so they survive save / load.
"""
from PyQt5 import QtCore, QtWidgets

from . import cell_layout as _ids

MIN_CELL = 14      # px: smallest cell a line drag may leave
HIT = 4            # px: how close the cursor must be to grab a line


class TableLayout(QtWidgets.QLayout):
    def __init__(self, cols=(), rows=(), fill_rows=True, parent=None):
        super().__init__(parent)
        # True: items stretch to their row height (grid / box panels);
        # False: one-row items keep their natural height (form panels).
        self.fill_rows = fill_rows
        self.cols = sorted(float(f) for f in cols if 0.0 < float(f) < 1.0)
        self.rows = sorted(float(f) for f in rows if 0.0 < float(f) < 1.0)
        self._items = []          # [QLayoutItem, r, c, rs, cs]
        self.setContentsMargins(6, 22, 6, 6)
        self.setSpacing(4)

    # ── table shape ─────────────────────────────────────────────────
    def ncols(self):
        return len(self.cols) + 1

    def nrows(self):
        return len(self.rows) + 1

    def content_rect(self):
        g = self.geometry()
        if not g.isValid() or g.isEmpty():
            pw = self.parentWidget()
            g = pw.rect() if pw is not None else QtCore.QRect(0, 0, 100, 100)
        m = self.contentsMargins()
        return g.adjusted(m.left(), m.top(), -m.right(), -m.bottom())

    def _edges(self, horizontal):
        cr = self.content_rect()
        if horizontal:
            return [cr.left() + round(f * cr.width()) for f in [0.0] + self.cols + [1.0]]
        return [cr.top() + round(f * cr.height()) for f in [0.0] + self.rows + [1.0]]

    def cell_rect(self, r, c, rs=1, cs=1):
        xs, ys = self._edges(True), self._edges(False)
        c2 = min(c + cs, len(xs) - 1)
        r2 = min(r + rs, len(ys) - 1)
        return QtCore.QRect(QtCore.QPoint(xs[c], ys[r]),
                            QtCore.QPoint(xs[c2] - 1, ys[r2] - 1))

    def cell_at(self, pt, clamp=False):
        """(row, col) under a point in parent coords, or None outside."""
        cr = self.content_rect()
        if not clamp and not cr.contains(pt):
            return None
        xs, ys = self._edges(True), self._edges(False)

        def idx(edges, v):
            for i in range(len(edges) - 1):
                if v < edges[i + 1]:
                    return i
            return len(edges) - 2
        return (max(0, idx(ys, pt.y())), max(0, idx(xs, pt.x())))

    def line_at(self, pt):
        """("c" | "r", index into cols / rows) of the interior line under
        `pt`, or None."""
        cr = self.content_rect()
        if not cr.adjusted(-HIT, -HIT, HIT, HIT).contains(pt):
            return None
        best = None
        for kind, edges, v in (("c", self._edges(True)[1:-1], pt.x()),
                               ("r", self._edges(False)[1:-1], pt.y())):
            for i, e in enumerate(edges):
                d = abs(v - e)
                if d <= HIT and (best is None or d < best[0]):
                    best = (d, kind, i)
        return None if best is None else (best[1], best[2])

    # ── line editing ────────────────────────────────────────────────
    def frac_at(self, kind, pt):
        cr = self.content_rect()
        if kind == "c":
            return (pt.x() - cr.left()) / max(1, cr.width())
        return (pt.y() - cr.top()) / max(1, cr.height())

    def _min_gap(self, kind):
        cr = self.content_rect()
        size = cr.width() if kind == "c" else cr.height()
        return MIN_CELL / max(1, size)

    def move_line(self, kind, i, frac):
        lines = self.cols if kind == "c" else self.rows
        gap = self._min_gap(kind)
        lo = (lines[i - 1] if i > 0 else 0.0) + gap
        hi = (lines[i + 1] if i + 1 < len(lines) else 1.0) - gap
        if lo <= hi:
            lines[i] = min(max(frac, lo), hi)
            self.invalidate()

    def add_line(self, kind, frac):
        """Split the column / row under `frac`. Items covering it grow by
        one so nothing moves on screen. Returns the new line index."""
        lines = self.cols if kind == "c" else self.rows
        gap = self._min_gap(kind)
        frac = min(max(frac, gap), 1.0 - gap)
        k = sum(1 for f in lines if f < frac)      # column / row being split
        lo = lines[k - 1] if k > 0 else 0.0
        hi = lines[k] if k < len(lines) else 1.0
        if frac - lo < gap or hi - frac < gap:
            return None
        lines.insert(k, frac)
        for e in self._items:
            a, n = (e[2], e[4]) if kind == "c" else (e[1], e[3])
            if a > k:
                a += 1
            elif a <= k < a + n:
                n += 1
            if kind == "c":
                e[2], e[4] = a, n
            else:
                e[1], e[3] = a, n
        self.invalidate()
        return k

    def remove_line(self, kind, i):
        """Merge the two columns / rows on either side of line i. Refused
        (returns False) if two items would end up in the same cell."""
        lines = self.cols if kind == "c" else self.rows
        if not 0 <= i < len(lines):
            return False
        saved = [list(e) for e in self._items]
        for e in self._items:
            a, n = (e[2], e[4]) if kind == "c" else (e[1], e[3])
            if a > i:
                a -= 1
            elif a + n - 1 > i:           # spans across the line
                n -= 1
            if kind == "c":
                e[2], e[4] = a, n
            else:
                e[1], e[3] = a, n
        if self._overlap():
            for e, s in zip(self._items, saved):
                e[1:] = s[1:]
            return False
        del lines[i]
        self.invalidate()
        return True

    def _overlap(self):
        seen = set()
        for it, r, c, rs, cs in self._items:
            if it.widget() is not None and it.widget().isHidden():
                continue
            cells = {(rr, cc) for rr in range(r, r + rs) for cc in range(c, c + cs)}
            if cells & seen:
                return True
            seen |= cells
        return False

    # ── items ───────────────────────────────────────────────────────
    def occupant(self, r, c, exclude=None):
        for e in self._items:
            w = e[0].widget()
            if w is exclude or (w is not None and w.isHidden()):
                continue
            if e[1] <= r < e[1] + e[3] and e[2] <= c < e[2] + e[4]:
                return e
        return None

    def free(self, r, c, rs, cs, exclude=None):
        if r < 0 or c < 0 or r + rs > self.nrows() or c + cs > self.ncols():
            return False
        return all(self.occupant(rr, cc, exclude) is None
                   for rr in range(r, r + rs) for cc in range(c, c + cs))

    def first_free(self):
        for r in range(self.nrows()):
            for c in range(self.ncols()):
                if self.occupant(r, c) is None:
                    return r, c
        return None

    def append_row(self):
        n = self.nrows()
        self.rows = [f * n / (n + 1) for f in self.rows] + [n / (n + 1)]
        self.invalidate()
        return n

    def add_at(self, w, r, c, rs=1, cs=1, align=None):
        self.addChildWidget(w)
        item = QtWidgets.QWidgetItem(w)
        if align is not None:
            item.setAlignment(QtCore.Qt.Alignment(align))
        self._items.append([item, r, c, rs, cs])
        self.invalidate()

    def add_layout_at(self, sub, r, c, rs=1, cs=1):
        self.addChildLayout(sub)
        self._items.append([sub, r, c, rs, cs])
        self.invalidate()

    def addItem(self, item):
        # Plain addWidget(): first free cell, else a new bottom row.
        cell = self.first_free()
        if cell is None:
            cell = (self.append_row(), 0)
        self._items.append([item, cell[0], cell[1], 1, 1])
        self.invalidate()

    def entry(self, w):
        for e in self._items:
            if e[0].widget() is w:
                return e
        return None

    def position(self, w):
        e = self.entry(w)
        return tuple(e[1:]) if e else None

    def set_position(self, w, r, c, rs, cs):
        e = self.entry(w)
        if e is not None:
            e[1:] = [r, c, rs, cs]
            self.invalidate()

    def getItemPosition(self, i):   # same shape as QGridLayout's
        return tuple(self._items[i][1:])

    def count(self):
        return len(self._items)

    def itemAt(self, i):
        return self._items[i][0] if 0 <= i < len(self._items) else None

    def takeAt(self, i):
        if 0 <= i < len(self._items):
            return self._items.pop(i)[0]
        return None

    # ── geometry ────────────────────────────────────────────────────
    def setGeometry(self, rect):
        super().setGeometry(rect)
        sp = max(0, self.spacing())
        lo, hi = sp // 2, sp - sp // 2      # gap split between neighbours
        nr, nc = self.nrows(), self.ncols()
        for it, r, c, rs, cs in self._items:
            if it.isEmpty():
                continue
            # Spacing only between cells, not along the table's outer edge
            # (same as QGridLayout, so drawing a table moves nothing).
            cell = self.cell_rect(r, c, rs, cs).adjusted(
                lo if c > 0 else 0, lo if r > 0 else 0,
                -hi if c + cs < nc else 0, -hi if r + rs < nr else 0)
            # Qt's own item placement (size bounded by the item's max size,
            # alignment honoured, centred otherwise) — the same thing
            # QGridLayout does, so drawing a table moves nothing. Form
            # panels keep one-row items at their natural height, top-aligned.
            w = it.widget()
            grows = w is not None and bool(
                w.sizePolicy().verticalPolicy() & QtWidgets.QSizePolicy.ExpandFlag)
            if rs == 1 and not self.fill_rows and not grows \
                    and not (it.alignment() & QtCore.Qt.AlignVertical_Mask):
                h = max(it.sizeHint().height(), it.minimumSize().height())
                cell.setHeight(min(cell.height(), h))
            it.setGeometry(cell)

    def _need(self, hint):
        """Content size at which every item fits its share of the table."""
        need_w = need_h = 0
        bx = [0.0] + self.cols + [1.0]
        by = [0.0] + self.rows + [1.0]
        sp = max(0, self.spacing())
        for it, r, c, rs, cs in self._items:
            if it.isEmpty():
                continue
            s = it.sizeHint() if hint else it.minimumSize()
            fw = bx[min(c + cs, len(bx) - 1)] - bx[c]
            fh = by[min(r + rs, len(by) - 1)] - by[r]
            need_w = max(need_w, (s.width() + sp) / max(fw, 1e-3))
            need_h = max(need_h, (s.height() + sp) / max(fh, 1e-3))
        m = self.contentsMargins()
        return QtCore.QSize(int(need_w) + m.left() + m.right(),
                            int(need_h) + m.top() + m.bottom())

    def sizeHint(self):
        return self._need(True)

    def minimumSize(self):
        m = self.contentsMargins()
        return QtCore.QSize(self.ncols() * MIN_CELL + m.left() + m.right(),
                            self.nrows() * MIN_CELL + m.top() + m.bottom())

    def expandingDirections(self):
        return QtCore.Qt.Horizontal | QtCore.Qt.Vertical

    # ── snapshot (undo) ─────────────────────────────────────────────
    def state(self):
        return (list(self.cols), list(self.rows),
                [(e[0], tuple(e[1:])) for e in self._items])

    def restore(self, st):
        cols, rows, pos = st
        self.cols, self.rows = list(cols), list(rows)
        by_item = {id(it): p for it, p in pos}
        for e in self._items:
            p = by_item.get(id(e[0]))
            if p is not None:
                e[1:] = list(p)
        self.invalidate()
        pw = self.parentWidget()
        if pw is not None:
            pw.update()


def table_of(panel):
    lay = panel.layout() if panel is not None else None
    return lay if isinstance(lay, TableLayout) else None


# ── turning a panel into a table ────────────────────────────────────────

def _install(panel, table, placed):
    """Swap the panel's layout for `table` and place the given entries:
    [(widget | QLayout, r, c, rs, cs, alignment)]."""
    old = panel.layout()
    if old is not None:
        m = old.contentsMargins()
        table.setContentsMargins(m.left(), m.top(), m.right(), m.bottom())
        sp = old.spacing()
        if sp >= 0:
            table.setSpacing(sp)
        subs = []
        while old.count():
            it = old.takeAt(0)
            if it is not None and it.layout() is not None:
                subs.append(it.layout())
        for sub in subs:
            sub.setParent(None)
        QtWidgets.QWidget().setLayout(old)    # detach and discard
    panel.setLayout(table)
    for obj, r, c, rs, cs, align in placed:
        if isinstance(obj, QtWidgets.QWidget):
            table.add_at(obj, r, c, rs, cs, align)
        else:
            table.add_layout_at(obj, r, c, rs, cs)
    table.activate()
    if hasattr(panel, "table_changed"):
        panel.table_changed()


def _collapse(bands):
    """Keep bands with a real size. Returns (kept boundary starts,
    {old index: new index})."""
    starts, mapping, j = [], {}, -1
    for i, (a, b) in enumerate(bands):
        if b - a >= 2 or j < 0:
            j += 1
            starts.append(a)
        mapping[i] = max(j, 0)
    return starts, mapping


def draw_from_current(panel):
    """Start a table that reproduces the panel's current look: lines go
    where the current layout's rows / columns are. Returns the table."""
    if table_of(panel) is not None:
        return table_of(panel)
    from_form = isinstance(panel.layout(), QtWidgets.QFormLayout)
    orig = {}
    if from_form:
        panel.layout().setGeometry(panel.rect())
        panel.layout().activate()
        for lay in _ids._panel_level_layouts(panel):
            for i in range(lay.count()):
                w = lay.itemAt(i).widget()
                if w is not None:
                    orig[w] = w.geometry()
    grid = _ids.convert_to_grid(panel)
    if grid is None:
        grid = QtWidgets.QGridLayout()
        grid.setContentsMargins(6, 22, 6, 6)
        panel.setLayout(grid)
    _ids.ensure_ids(panel, grid)
    grid.setGeometry(panel.rect())
    grid.activate()
    m = grid.contentsMargins()
    cr = panel.rect().adjusted(m.left(), m.top(), -m.right(), -m.bottom())
    col_bands = [(grid.cellRect(0, c).left(), grid.cellRect(0, c).right())
                 for c in range(grid.columnCount())]
    row_bands = [(grid.cellRect(r, 0).top(), grid.cellRect(r, 0).bottom())
                 for r in range(grid.rowCount())]
    cstarts, cmap = _collapse(col_bands)
    rstarts, rmap = _collapse(row_bands)
    half = max(0, grid.spacing()) / 2.0
    cols = [(x - half - cr.left()) / max(1, cr.width()) for x in cstarts[1:]]
    rows = [(y - half - cr.top()) / max(1, cr.height()) for y in rstarts[1:]]
    placed = []
    for i in range(grid.count()):
        it = grid.itemAt(i)
        if it.spacerItem() is not None:
            continue
        r, c, rs, cs = grid.getItemPosition(i)
        nr, nc = rmap.get(r, 0), cmap.get(c, 0)
        nre = rmap.get(r + rs - 1, nr)
        nce = cmap.get(c + cs - 1, nc)
        obj = it.widget() if it.widget() is not None else it.layout()
        if obj is not None:
            placed.append((obj, nr, nc, nre - nr + 1, nce - nc + 1,
                           it.alignment()))
    hsp = grid.horizontalSpacing() if grid.horizontalSpacing() >= 0 else 4
    if from_form and cols:
        # The label / field line goes where the form's fields really start
        # (a full-width row flattened into the grid can widen column 0).
        lefts = [g.left() for w, g in orig.items()
                 if not w.property("_bl_form_span") and g.left() > cr.left() + 2]
        if lefts:
            x = min(lefts) - hsp / 2.0
            f = (x - cr.left()) / max(1, cr.width())
            if 0.0 < f < (cols[1] if len(cols) > 1 else 1.0):
                cols[0] = f
    table = TableLayout(cols, rows, fill_rows=not from_form)
    _install(panel, table, placed)           # (discards `grid`)
    # Items that shared a full-width form row: draw a column line between
    # each pair at its real position and give each item its real width.
    spanners = [w for w in orig if w.property("_bl_form_span")]
    if spanners:
        crt = table.content_rect()
        sp = hsp
        for w in sorted(spanners, key=lambda x: orig[x].left())[:-1]:
            v = orig[w].right() + 1 + sp / 2.0
            table.add_line("c", (v - crt.left()) / max(1, crt.width()))
        xs = table._edges(True)
        for w in spanners:
            pos = table.position(w)
            if pos is None:
                continue
            g = orig[w]
            hit = [i for i in range(len(xs) - 1)
                   if g.left() <= (xs[i] + xs[i + 1]) / 2.0 <= g.right()]
            if hit:
                table.set_position(w, pos[0], hit[0], pos[2], hit[-1] - hit[0] + 1)
        table.activate()
    return table


def remove_table(panel):
    """Back to a plain grid with the same cell positions (the panel's
    original preset layout returns on the next load)."""
    table = table_of(panel)
    if table is None:
        return
    entries = [(e[0], e[1], e[2], e[3], e[4]) for e in table._items]
    while table.count():
        table.takeAt(0)
    m = table.contentsMargins()
    QtWidgets.QWidget().setLayout(table)
    grid = QtWidgets.QGridLayout()
    grid.setContentsMargins(m.left(), m.top(), m.right(), m.bottom())
    panel.setLayout(grid)
    for it, r, c, rs, cs in entries:
        if it.widget() is not None:
            grid.addWidget(it.widget(), r, c, rs, cs)
        elif it.layout() is not None:
            it.layout().setParent(None)
            grid.addLayout(it.layout(), r, c, rs, cs)
    if hasattr(panel, "table_changed"):
        panel.table_changed()


# ── persistence ─────────────────────────────────────────────────────────

def table_spec(panel):
    table = table_of(panel)
    if table is None:
        return None
    _ids.ensure_ids(panel, table)
    items = {}
    for i in range(table.count()):
        w = table.itemAt(i).widget()
        if w is None:
            continue
        cid = _ids.item_id(panel, w)
        if cid:
            items[cid] = list(table.getItemPosition(i))
    return {"cols": [round(f, 4) for f in table.cols],
            "rows": [round(f, 4) for f in table.rows],
            "items": items}


def apply_spec(panel, spec):
    """Rebuild the panel's saved table (load / paste / undo of delete).
    Items not in the saved map go to the first free cell."""
    if not isinstance(spec, dict):
        return False
    from_form = isinstance(panel.layout(), QtWidgets.QFormLayout)
    grid = _ids.convert_to_grid(panel)       # same ids as when drawn
    if grid is None:
        return False
    _ids.ensure_ids(panel, grid)
    saved = spec.get("items") or {}
    placed, loose = [], []
    for i in range(grid.count()):
        it = grid.itemAt(i)
        if it.spacerItem() is not None:
            continue
        w = it.widget()
        obj = w if w is not None else it.layout()
        if obj is None:
            continue
        pos = saved.get(_ids.item_id(panel, w)) if w is not None else None
        if isinstance(pos, (list, tuple)) and len(pos) == 4:
            placed.append((obj,) + tuple(int(v) for v in pos) + (it.alignment(),))
        else:
            loose.append(obj)
    table = TableLayout(spec.get("cols") or [], spec.get("rows") or [],
                        fill_rows=not from_form)
    _install(panel, table, placed)
    for obj in loose:
        cell = table.first_free() or (table.append_row(), 0)
        if isinstance(obj, QtWidgets.QWidget):
            table.add_at(obj, cell[0], cell[1])
        else:
            table.add_layout_at(obj, cell[0], cell[1])
    return True
