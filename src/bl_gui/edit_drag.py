"""Edit-mode input guard and drag-to-reorder for motor cards and buttons.

While edit mode is on, `EditModeGuard` (an application event filter)
owns every left click, key press and wheel event aimed at anything
inside a Panel, so no widget can fire a caput / shell action while the
user is arranging the layout. A left press on a motor card or a saved
CfgButton starts a drag; a press anywhere else in a panel is forwarded
to the Panel's own move/resize handling. Right clicks pass through so
the edit context menus keep working.

Motor cards can be dropped into any panel and snap into its layout.
Buttons — any top-level panel item that is or contains a button — are
placed in the cells of a table the user draws on the panel (see
table_layout): drop on an empty cell to move there, on an occupied cell
to swap, and drag the orange corner handle to span several cells.
Panels without a drawn table don't move their buttons.
"""
from PyQt5 import QtCore, QtWidgets

from . import cell_layout as cells
from .motor import MC
from .table_layout import table_of


def enclosing_panel(w):
    from .widgets import Panel
    while w is not None:
        if isinstance(w, Panel):
            return w
        w = w.parentWidget()
    return None


# ── layout helpers ──────────────────────────────────────────────────────

def layout_containing(lay, w):
    """The layout (possibly nested) whose direct item is widget `w`."""
    if lay is None:
        return None
    for i in range(lay.count()):
        it = lay.itemAt(i)
        cw = it.widget()
        if cw is w:
            return lay
        sub = it.layout()
        if sub is not None:
            found = layout_containing(sub, w)
            if found is not None:
                return found
        elif (cw is not None and not isinstance(cw, MC)
              and cw.layout() is not None and cw.isAncestorOf(w)):
            found = layout_containing(cw.layout(), w)
            if found is not None:
                return found
    return None


def slot_of(lay, w):
    """Position of `w` in `lay`, in the unit `insert_at` takes
    (item index for box layouts, row for form / grid layouts)."""
    if isinstance(lay, QtWidgets.QFormLayout):
        return lay.getWidgetPosition(w)[0]
    if isinstance(lay, QtWidgets.QGridLayout):
        return lay.getItemPosition(lay.indexOf(w))[0]
    return lay.indexOf(w)


def detach(lay, w):
    """Take `w` out of `lay` without deleting it."""
    if isinstance(lay, QtWidgets.QFormLayout):
        lay.takeRow(w)
    else:
        lay.removeWidget(w)


def _end_index(box):
    """Index just before any trailing stretch / spacer items."""
    n = box.count()
    while n > 0 and box.itemAt(n - 1).spacerItem() is not None:
        n -= 1
    return n


def insert_at(lay, pos, w):
    """Insert `w` into `lay` at `pos` (None = end, before trailing
    stretch). Grid layouts always append a full-width row."""
    if isinstance(lay, QtWidgets.QBoxLayout):
        lay.insertWidget(_end_index(lay) if pos is None else pos, w)
    elif isinstance(lay, QtWidgets.QFormLayout):
        if pos is None or pos >= lay.rowCount():
            lay.addRow(w)
        else:
            lay.insertRow(pos, w)
    elif isinstance(lay, QtWidgets.QGridLayout):
        lay.addWidget(w, lay.rowCount(), 0, 1, max(1, lay.columnCount()))
    else:
        lay.addWidget(w)


def _is_horizontal(lay):
    return (isinstance(lay, QtWidgets.QBoxLayout)
            and lay.direction() in (QtWidgets.QBoxLayout.LeftToRight,
                                    QtWidgets.QBoxLayout.RightToLeft))


def _rect_in(panel, w):
    return QtCore.QRect(w.mapTo(panel, QtCore.QPoint(0, 0)), w.size())


# ── motor cards ─────────────────────────────────────────────────────────

def mcs_in_order(panel):
    """Motor cards of `panel` in on-screen (layout) order."""
    out = []

    def walk(lay):
        for i in range(lay.count()):
            it = lay.itemAt(i)
            w = it.widget()
            if isinstance(w, MC):
                out.append(w)
            elif it.layout() is not None:
                walk(it.layout())
            elif w is not None and w.layout() is not None:
                walk(w.layout())

    if panel.layout() is not None:
        walk(panel.layout())
    seen = {id(m) for m in out}
    out.extend(m for m in panel.findChildren(MC) if id(m) not in seen)
    return out


def _find_mc_container(panel, exclude=None):
    """Layout holding the panel's motor cards, or its top layout. Pure."""
    for m in mcs_in_order(panel):
        if m is exclude:
            continue
        lay = layout_containing(panel.layout(), m)
        if lay is not None:
            return lay
    return panel.layout()


def mc_container(panel, exclude=None):
    """Like _find_mc_container, but makes the panel ready to take a motor
    card: installs a row layout when there is none, and turns an empty
    "+ Panel" column into a row (the loader rebuilds a motor-only panel
    as a row, so this keeps runtime and reload identical)."""
    lay = _find_mc_container(panel, exclude)
    if lay is not None and lay is not panel.layout():
        return lay
    if lay is None or (isinstance(lay, QtWidgets.QVBoxLayout) and not any(
            lay.itemAt(i).widget() is not None for i in range(lay.count()))):
        if lay is not None:
            QtWidgets.QWidget().setLayout(lay)   # discard the empty layout
        lay = QtWidgets.QHBoxLayout()
        lay.setContentsMargins(6, 22, 6, 6)
        lay.setSpacing(3)
        lay.addStretch()
        panel.setLayout(lay)
    return lay


def _mc_siblings(panel, lay, exclude):
    return [m for m in mcs_in_order(panel)
            if m is not exclude and layout_containing(panel.layout(), m) is lay]


def mc_index(panel, mc):
    """Index of `mc` among the motor cards of its own container."""
    lay = layout_containing(panel.layout(), mc)
    sibs = [m for m in mcs_in_order(panel)
            if layout_containing(panel.layout(), m) is lay]
    return sibs.index(mc) if mc in sibs else len(sibs)


def _drop_index(panel, lay, items, gpos):
    """How many of `items` come before the cursor along `lay`'s axis."""
    p = panel.mapFromGlobal(gpos)
    k = 0
    for w in items:
        r = _rect_in(panel, w)
        if isinstance(lay, QtWidgets.QGridLayout):
            before = r.bottom() < p.y() or (
                r.top() <= p.y() <= r.bottom() and r.center().x() < p.x())
        elif _is_horizontal(lay):
            before = r.center().x() < p.x()
        else:
            before = r.center().y() < p.y()
        k += bool(before)
    return k


def _hint_for(panel, lay, items, k):
    """Drop-indicator line (panel coords) before items[k] / after last."""
    if not items:
        return ("panel",)
    horizontal = _is_horizontal(lay)
    if isinstance(lay, QtWidgets.QGridLayout):
        horizontal = True
    if k < len(items):
        r = _rect_in(panel, items[k])
        edge = r.left() - 2 if horizontal else r.top() - 2
    else:
        r = _rect_in(panel, items[-1])
        edge = r.right() + 2 if horizontal else r.bottom() + 2
    if horizontal:
        return ("line", edge, r.top(), edge, r.bottom())
    return ("line", r.left(), edge, r.right(), edge)


def move_mc(win, mc, target, k):
    """Move `mc` into `target` as its k-th motor card."""
    src = enclosing_panel(mc)
    if src is not None:
        src_lay = layout_containing(src.layout(), mc)
        if src_lay is not None:
            detach(src_lay, mc)
    lay = mc_container(target, exclude=mc)
    sibs = _mc_siblings(target, lay, mc)
    if k < len(sibs):
        pos = slot_of(lay, sibs[k])
    elif sibs:
        pos = slot_of(lay, sibs[-1]) + 1
    else:
        pos = None
    insert_at(lay, pos, mc)
    mc.set_edit_mode(bool(getattr(win, "_edit_mode", False)))
    mc.show()
    touched = getattr(win, "_mc_touched", None)
    if touched is not None:
        for p in (src, target):
            if p is not None:
                touched.add(p.key)


# ── the guard ───────────────────────────────────────────────────────────

_MOUSE = (QtCore.QEvent.MouseButtonPress, QtCore.QEvent.MouseButtonRelease,
          QtCore.QEvent.MouseButtonDblClick, QtCore.QEvent.MouseMove)
_BLOCK = (QtCore.QEvent.KeyPress, QtCore.QEvent.KeyRelease,
          QtCore.QEvent.Wheel, QtCore.QEvent.MouseButtonDblClick)


class EditModeGuard(QtCore.QObject):
    def __init__(self, win):
        super().__init__(win)
        self.win = win
        self._ghost = None
        self._reset()

    def _reset(self):
        self._mode = None          # None | "panel" | "item"
        self._panel = None
        self._item = None
        self._press = None
        self._grab = QtCore.QPoint()
        self._dragging = False
        self._hint_panel = None

    def cancel(self):
        if self._mode == "panel" and self._panel is not None:
            self._panel._drag = self._panel._resize = False
        self._clear_feedback()
        self._reset()

    # ── filter ──────────────────────────────────────────────────────
    def eventFilter(self, obj, ev):
        t = ev.type()
        if t not in _MOUSE and t not in _BLOCK:
            return False
        if self._mode is not None:
            if t == QtCore.QEvent.KeyPress and ev.key() == QtCore.Qt.Key_Escape:
                self.cancel()
                return True
            if t in (QtCore.QEvent.MouseMove, QtCore.QEvent.MouseButtonRelease):
                return self._continue(ev)
        if t == QtCore.QEvent.MouseMove:
            return False           # hover; nothing pressed
        if not obj.isWidgetType() or obj.window() is not self.win:
            return False
        panel = enclosing_panel(obj)
        if panel is None or self._always_enabled(obj, panel):
            return False
        if (t == QtCore.QEvent.MouseButtonPress
                and ev.button() == QtCore.Qt.LeftButton):
            grip = self._span_grip(panel, ev.globalPos())
            if grip is not None:            # orange corner handle of an item
                self._panel, self._item, self._mode = panel, grip, "span"
                self._span_before = table_of(panel).state()
                self._span_new = None
                return True
        if obj is panel:
            return False
        if t in _BLOCK:
            return True
        if t == QtCore.QEvent.MouseButtonRelease:
            return ev.button() != QtCore.Qt.RightButton
        # MouseButtonPress
        if ev.button() == QtCore.Qt.RightButton:
            return False           # context menus stay available
        if ev.button() != QtCore.Qt.LeftButton:
            return True
        item = self._draggable(obj, panel)
        self._panel = panel
        if item is not None:
            self._mode = "item"
            self._item = item
            self._press = ev.globalPos()
            self._grab = item.mapFromGlobal(ev.globalPos())
        else:
            self._mode = "panel"
            panel.mousePressEvent(self._mapped(ev, panel))
        return True

    @staticmethod
    def _always_enabled(obj, panel):
        w = obj
        while w is not None and w is not panel:
            if w.property("_bl_gui_always_enabled"):
                return True
            w = w.parentWidget()
        return False

    @staticmethod
    def _draggable(obj, panel):
        w = obj
        while w is not None and w is not panel:
            if isinstance(w, MC):
                return w
            w = w.parentWidget()
        return cells.movable_item(panel, obj)

    @staticmethod
    def _span_grip(panel, gpos):
        """Movable item whose corner handle (drawn by the table overlay)
        is under `gpos`, or None."""
        table = table_of(panel)
        if table is None or not panel._edit:
            return None
        pt = panel.mapFromGlobal(gpos)
        h = 11
        for i in range(table.count()):
            w = table.itemAt(i).widget()
            if w is None or w.isHidden() or not cells.is_movable(panel, w):
                continue
            cell = table.cell_rect(*table.getItemPosition(i))
            if cell.right() - h <= pt.x() <= cell.right() + 2 and \
                    cell.bottom() - h <= pt.y() <= cell.bottom() + 2:
                return w
        return None

    @staticmethod
    def _mapped(ev, w):
        return type(ev)(ev.type(), w.mapFromGlobal(ev.globalPos()),
                        ev.globalPos(), ev.button(), ev.buttons(),
                        ev.modifiers())

    def _continue(self, ev):
        t = ev.type()
        try:
            if self._mode == "panel":
                if t == QtCore.QEvent.MouseMove:
                    self._panel.mouseMoveEvent(self._mapped(ev, self._panel))
                    return True
                if ev.button() != QtCore.Qt.LeftButton:
                    return True
                self._panel.mouseReleaseEvent(self._mapped(ev, self._panel))
                self._reset()
                return True
            if self._mode == "span":
                if t == QtCore.QEvent.MouseMove:
                    self._track_span(ev.globalPos())
                elif ev.button() == QtCore.Qt.LeftButton:
                    self._finish_span()
                    self._reset()
                return True
            if self._mode == "blocked":
                if t == QtCore.QEvent.MouseButtonRelease:
                    self._reset()
                return True
            # item
            if t == QtCore.QEvent.MouseMove:
                if not self._dragging and (ev.globalPos() - self._press).manhattanLength() \
                        >= QtWidgets.QApplication.startDragDistance():
                    if not isinstance(self._item, MC) and table_of(self._panel) is None:
                        QtWidgets.QToolTip.showText(
                            ev.globalPos(),
                            "To place buttons, right-click the panel → "
                            "Draw Table, then drag buttons into its cells.")
                        self._mode = "blocked"
                        return True
                    self._start_drag()
                if self._dragging:
                    self._track(ev.globalPos())
                return True
            if ev.button() != QtCore.Qt.LeftButton:
                return True
            if self._dragging:
                self._drop(ev.globalPos())
            else:
                self._click()
            self._clear_feedback()
            self._reset()
            return True
        except RuntimeError:       # a widget died mid-gesture
            self._clear_feedback()
            self._reset()
            return True

    # ── click / drag ────────────────────────────────────────────────
    def _click(self):
        if isinstance(self._item, MC) and hasattr(self.win, "_select_widget"):
            self.win._select_widget(self._item)
        elif hasattr(self.win, "_select_panel"):
            self.win._select_panel(self._panel.key)

    def _start_drag(self):
        self._dragging = True
        ghost = QtWidgets.QLabel(self.win)
        ghost.setPixmap(self._item.grab())
        ghost.setAttribute(QtCore.Qt.WA_TransparentForMouseEvents)
        ghost.setStyleSheet("border:2px dashed #f39c12;background:transparent;")
        ghost.adjustSize()
        ghost.show()
        ghost.raise_()
        self._ghost = ghost
        QtWidgets.QApplication.setOverrideCursor(QtCore.Qt.ClosedHandCursor)

    def _target_panel(self, gpos):
        """Topmost visible panel under the cursor on the current tab."""
        from .widgets import Panel
        canvas = self._panel.parentWidget() if self._panel is not None else None
        if canvas is None:
            return None
        local = canvas.mapFromGlobal(gpos)
        for child in reversed(canvas.children()):
            if isinstance(child, Panel) and child.isVisible() \
                    and child.geometry().contains(local):
                return child
        return None

    def _plan(self, gpos):
        """(target panel, items-in-container, layout, index) or None."""
        target = self._target_panel(gpos)
        if target is None:
            return None
        lay = _find_mc_container(target, exclude=self._item)
        items = _mc_siblings(target, lay, self._item) if lay is not None else []
        return target, items, lay, _drop_index(target, lay, items, gpos)

    def _cell_plan(self, gpos):
        """For a button drag in a table panel: (table, plan) or None when
        the cursor isn't over the table. plan = ("move", (r, c, rs, cs))
        | ("swap", other_widget) | ("noop",)."""
        panel, w = self._panel, self._item
        table = table_of(panel)
        if table is None:
            return None
        cell = table.cell_at(panel.mapFromGlobal(gpos))
        if cell is None:
            return None
        r, c = cell
        old = table.position(w)
        if old is None:
            return None
        if (r, c) == old[:2]:
            return table, ("noop",)
        occ = table.occupant(r, c, exclude=w)
        if occ is not None and occ[0].widget() is not None:
            return table, ("swap", occ[0].widget())
        if occ is not None:
            return None
        # Free anchor: keep as much of the item's span as fits.
        _r0, _c0, rs, cs = old
        for nrs in range(rs, 0, -1):
            for ncs in range(cs, 0, -1):
                if table.free(r, c, nrs, ncs, exclude=w):
                    return table, ("move", (r, c, nrs, ncs))
        return None

    def _track(self, gpos):
        if self._ghost is not None:
            self._ghost.move(self.win.mapFromGlobal(gpos) - self._grab)
        if not isinstance(self._item, MC):
            self._track_cell(gpos)
            return
        plan = self._plan(gpos)
        hint_panel = plan[0] if plan else None
        if self._hint_panel is not None and self._hint_panel is not hint_panel:
            self._hint_panel.set_drop_hint(None)
        self._hint_panel = hint_panel
        if plan:
            target, items, lay, k = plan
            target.set_drop_hint(_hint_for(target, lay, items, k))

    def _track_cell(self, gpos):
        panel = self._panel
        self._hint_panel = panel
        cp = self._cell_plan(gpos)
        if cp is None or cp[1][0] == "noop":
            panel.set_table_hints([])
            return
        table, plan = cp
        if plan[0] == "move":
            panel.set_table_hints([(table.cell_rect(*plan[1]), "#f39c12")])
        else:   # swap: target cells orange, where the other item goes blue
            other = plan[1]
            panel.set_table_hints([
                (table.cell_rect(*table.position(other)), "#f39c12"),
                (table.cell_rect(*table.position(self._item)), "#3498db")])

    def _track_span(self, gpos):
        panel, w = self._panel, self._item
        table = table_of(panel)
        self._hint_panel = panel
        if table is None or table.position(w) is None:
            return
        r, c, _rs, _cs = table.position(w)
        cr, cc = table.cell_at(panel.mapFromGlobal(gpos), clamp=True)
        rs, cs = max(1, cr - r + 1), max(1, cc - c + 1)
        if table.free(r, c, rs, cs, exclude=w):
            self._span_new = (r, c, rs, cs)
        if self._span_new is not None:
            panel.set_table_hints([(table.cell_rect(*self._span_new), "#f39c12")])

    def _finish_span(self):
        panel, w = self._panel, self._item
        table = table_of(panel)
        new = getattr(self, "_span_new", None)
        panel.set_table_hints([])
        if table is None or new is None or table.position(w) == new:
            return
        table.set_position(w, *new)
        panel.table_changed()
        panel._record_table_op(f"Span {self._label(w)!r} over {new[2]}×{new[3]} cells",
                               self._span_before)

    @staticmethod
    def _label(w):
        if isinstance(w, QtWidgets.QAbstractButton) and w.text():
            return w.text()
        return getattr(w, "field_id", None) or type(w).__name__

    def _drop(self, gpos):
        if not isinstance(self._item, MC):
            self._drop_cell(gpos)
            return
        plan = self._plan(gpos)
        if plan is None:
            return
        target, items, lay, k = plan
        win = self.win
        mc, src = self._item, self._panel
        old_k = mc_index(src, mc)
        if target is src and k == old_k:
            return
        move_mc(win, mc, target, k)
        if hasattr(win, "_record_op"):
            win._record_op(f"Move motor {mc._label!r}",
                           lambda: move_mc(win, mc, src, old_k),
                           lambda: move_mc(win, mc, target, k))

    def _drop_cell(self, gpos):
        panel, w = self._panel, self._item
        panel.set_table_hints([])
        cp = self._cell_plan(gpos)
        if cp is None:
            QtWidgets.QToolTip.showText(
                gpos, "Drop the button inside a cell of this panel's table.")
            return
        table, plan = cp
        if plan[0] == "noop":
            return
        before = table.state()
        if plan[0] == "move":
            table.set_position(w, *plan[1])
            desc = f"Move {self._label(w)!r} to cell {plan[1][:2]}"
        else:
            other = plan[1]
            pw, po = table.position(w), table.position(other)
            table.set_position(w, *po)
            table.set_position(other, *pw)
            desc = f"Swap {self._label(w)!r} and {self._label(other)!r}"
        panel.table_changed()
        panel._record_table_op(desc, before)

    def _clear_feedback(self):
        if self._ghost is not None:
            self._ghost.hide()
            self._ghost.deleteLater()
            self._ghost = None
            QtWidgets.QApplication.restoreOverrideCursor()
        if self._hint_panel is not None:
            try:
                self._hint_panel.set_drop_hint(None)
                self._hint_panel.set_table_hints([])
            except RuntimeError:
                pass
            self._hint_panel = None
