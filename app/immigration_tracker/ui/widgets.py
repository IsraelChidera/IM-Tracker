"""Reusable UI building blocks: report visuals, responsive grid, column-driven table, background tasks."""
from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date
from typing import Any, Callable

from PySide6.QtCore import (QAbstractTableModel, QEvent, QModelIndex, QObject, QRectF, QSize,
                            QSortFilterProxyModel, Qt, QThread, QTimer, Signal, Slot)
from PySide6.QtGui import QColor, QFont, QFontMetrics, QPainter, QPen
from PySide6.QtWidgets import (QAbstractItemView, QBoxLayout, QComboBox, QCompleter, QFrame, QGridLayout, QHBoxLayout,
                               QHeaderView, QLabel, QStyle, QStyledItemDelegate, QStyleOptionViewItem,
                               QTableView, QVBoxLayout, QWidget)

from ..db import ROLES
from .theme import tone_colors

SORT_ROLE = Qt.UserRole + 1
KIND_ROLE = Qt.UserRole + 2

ROLE_HELP = {
    "Owner": "Receives every notice and reminder first",
    "Manager": "Escalations if still not started · Owner copied",
    "Partner": "Final escalation · Owner and Managers copied",
}


def role_combo(current: str = "Owner") -> QComboBox:
    """Role dropdown whose items explain who receives what."""
    cb = QComboBox()
    for role in ROLES:
        cb.addItem(f"{role}  —  {ROLE_HELP[role]}", role)
        cb.setItemData(cb.count() - 1, ROLE_HELP[role], Qt.ToolTipRole)
    cb.setCurrentIndex(max(cb.findData(current), 0))
    cb.setToolTip("The Owner gets every reminder. If an item is still not started, it is escalated to Managers "
                  "and then Partners.")
    return cb


def make_searchable(cb: QComboBox, placeholder: str) -> None:
    """Let the user type to filter a long dropdown (matches anywhere in the item text)."""
    cb.setEditable(True)
    cb.setInsertPolicy(QComboBox.NoInsert)
    cb.lineEdit().setPlaceholderText(placeholder)
    comp = cb.completer()
    comp.setCompletionMode(QCompleter.PopupCompletion)
    comp.setFilterMode(Qt.MatchContains)
    comp.setCaseSensitivity(Qt.CaseInsensitive)


class _DropdownPolish(QObject):
    """App-wide: styled list items (so the stylesheet's item height/hover apply) and a hand cursor on every dropdown."""

    def eventFilter(self, obj, event) -> bool:
        if event.type() == QEvent.Polish and isinstance(obj, QComboBox) and not obj.property("_polished"):
            obj.setProperty("_polished", True)
            obj.setItemDelegate(QStyledItemDelegate(obj))
            obj.setCursor(Qt.PointingHandCursor)
        return False


def polish_dropdowns(app) -> None:
    if getattr(app, "_dropdown_polish", None) is None:
        app._dropdown_polish = _DropdownPolish(app)
        app.installEventFilter(app._dropdown_polish)


def fmt_date(d: date | None) -> str:
    return d.strftime("%d-%b-%Y") if d else "—"


def plural(n: int, word: str, many: str | None = None) -> str:
    """'1 record', '3 records'."""
    return f"{n} {word if n == 1 else (many or word + 's')}"


def debounced(parent: QObject, ms: int, fn: Callable[[], None]) -> QTimer:
    """A single-shot timer that calls `fn` once input has been quiet for `ms` (restart it on every change)."""
    t = QTimer(parent)
    t.setSingleShot(True)
    t.setInterval(ms)
    t.timeout.connect(fn)
    return t


# --- Background work ------------------------------------------------------------------

class _Worker(QObject):
    done = Signal(object, object)  # result, exception

    def __init__(self, fn: Callable[[], Any]):
        super().__init__()
        self.fn = fn

    @Slot()
    def run(self) -> None:
        try:
            result = self.fn()
        except Exception as exc:  # handed back to the UI thread, which decides how to report it
            self.done.emit(None, exc)
        else:
            self.done.emit(result, None)


class _Relay(QObject):
    """Lives in the UI thread, so the callback runs there (queued), never in the worker thread. It also stops
    and releases the worker thread once the result is in."""

    def __init__(self, parent: QObject, callback: Callable[[Any, Exception | None], None], job: tuple):
        super().__init__(parent)
        self.callback, self.job = callback, job

    @Slot(object, object)
    def deliver(self, result, error) -> None:
        thread = self.job[0]
        thread.quit()
        thread.wait()           # returns at once: the work is done, only the event loop was left running
        _JOBS.discard(self.job)  # the thread and worker are released here, in the UI thread
        try:
            self.callback(result, error)
        finally:
            self.deleteLater()


def run_in_background(parent: QObject, fn: Callable[[], Any],
                      on_done: Callable[[Any, Exception | None], None]) -> QThread:
    """Run `fn` on a worker thread (for email sending etc.) and call `on_done(result, error)` in the UI thread.
    `fn` must not touch widgets or the UI thread's database connection.

    The thread has no Qt parent on purpose: deleting a parent while its thread still runs aborts the app.
    If `parent` is deleted first, the callback is skipped and the thread simply finishes on its own."""
    thread = QThread()
    worker = _Worker(fn)
    worker.moveToThread(thread)
    job = (thread, worker)
    _JOBS.add(job)
    relay = _Relay(parent, on_done, job)
    thread.started.connect(worker.run)
    worker.done.connect(relay.deliver)
    thread.start()
    return thread


_JOBS: set = set()  # running (thread, worker) pairs; keeps them alive and lets the app wait on exit


def wait_for_background_jobs(timeout_ms: int = 30_000) -> bool:
    """On exit: let an email that is being sent finish (a thread destroyed mid-run would crash the app)."""
    for thread, _ in list(_JOBS):
        try:
            if thread.isRunning() and not thread.wait(timeout_ms):
                return False
        except RuntimeError:  # already deleted
            pass
    return True


# --- Layout -----------------------------------------------------------------------------

class ResponsiveGrid(QWidget):
    """Lays its items out in as many columns as fit (each at least `min_width` wide), so the dashboard
    reflows from one row on a wide monitor to two or three rows on a laptop or narrow window."""

    def __init__(self, min_width: int, spacing: int = 12, max_columns: int | None = None):
        super().__init__()
        self.min_width, self.max_columns = min_width, max_columns
        self.grid = QGridLayout(self)
        self.grid.setContentsMargins(0, 0, 0, 0)
        self.grid.setSpacing(spacing)
        self.items: list[tuple[QWidget, int]] = []
        self._columns = 0
        # Without this the current column count fixes the minimum width, so the grid could never be given
        # the narrower size it needs to reflow into fewer columns.
        self.setMinimumWidth(min_width)

    def add(self, widget: QWidget, span: int = 1) -> None:
        self.items.append((widget, span))
        self._columns = 0
        self._relayout(self.width())

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._relayout(event.size().width())

    @staticmethod
    def _hidden(w: QWidget) -> bool:
        # A widget not yet placed in a window also reports isHidden(); only an explicit hide() counts here.
        return w.isHidden() and w.testAttribute(Qt.WA_WState_ExplicitShowHide)

    def _relayout(self, width: int) -> None:
        visible = [(w, s) for w, s in self.items if not self._hidden(w)]
        total = sum(s for _, s in visible) or 1
        fit = max(1, (width + self.grid.spacing()) // (self.min_width + self.grid.spacing())) if width > 0 else total
        cols = min(total, fit, self.max_columns or total)
        if all(s == 1 for _, s in visible) and cols < total:
            cols = -(-total // -(-total // cols))  # balance the rows: 6 cards in 4 columns become 3 + 3
        key = (cols, tuple(id(w) for w, _ in visible))
        if key == self._columns:
            return
        self._columns = key
        for w, _ in self.items:
            self.grid.removeWidget(w)
        for c in range(self.grid.columnCount()):
            self.grid.setColumnStretch(c, 0)
        if visible and all(s == 1 for _, s in visible) and len(visible) % cols:
            # Equal cards with a short last row (e.g. 5 cards as 3 + 2): lay them on a finer grid so the last
            # row's cards share the full width equally instead of one card stretching double.
            last = len(visible) % cols
            fine = cols * last // math.gcd(cols, last)
            for i, (w, _) in enumerate(visible):
                in_last = i >= len(visible) - last
                span = fine // last if in_last else fine // cols
                r, k = divmod(i, cols)
                self.grid.addWidget(w, r, k * span if not in_last else (i - (len(visible) - last)) * span, 1, span)
            for i in range(fine):
                self.grid.setColumnStretch(i, 1)
            return
        rows: list[list[list]] = [[]]
        c = 0
        for w, span in visible:
            span = min(span, cols)
            if c + span > cols:
                rows.append([])
                c = 0
            rows[-1].append([w, c, span])
            c += span
        for r, row in enumerate(rows):
            if row:  # the last item of a short row stretches to fill it, so no gap is left on the right
                last = row[-1]
                last[2] = cols - last[1]
            for w, col, span in row:
                self.grid.addWidget(w, r, col, 1, span)
        for i in range(cols):
            self.grid.setColumnStretch(i, 1)

    def refresh_layout(self) -> None:
        """Call after showing/hiding items."""
        self._columns = 0
        self._relayout(self.width())


class ElidedLabel(QLabel):
    """One-line label that ends in “…” instead of wrapping or forcing the window wider; full text in the tooltip."""

    def __init__(self, text: str = ""):
        super().__init__()
        self.setMinimumWidth(1)
        self.setText(text)

    def setText(self, text: str) -> None:  # noqa: N802 (Qt naming)
        self._full = text
        self.setToolTip(text)
        super().setText(text)

    def minimumSizeHint(self) -> QSize:
        return QSize(1, super().minimumSizeHint().height())

    def paintEvent(self, event) -> None:
        p = QPainter(self)
        p.setPen(self.palette().color(self.foregroundRole()))
        p.setFont(self.font())
        text = self.fontMetrics().elidedText(self._full, Qt.ElideRight, self.width())
        p.drawText(self.rect(), int(self.alignment()) | Qt.AlignVCenter, text)


class SplitBar(QWidget):
    """A toolbar with a left and a right group side by side, stacked (right group below) when the window is
    narrower than `breakpoint`, so filters and buttons never force a horizontal scroll bar."""

    def __init__(self, breakpoint: int, spacing: int = 8):
        super().__init__()
        self.breakpoint = breakpoint
        self.left = QHBoxLayout()
        self.left.setSpacing(spacing)
        self.right = QHBoxLayout()
        self.right.setSpacing(spacing)
        self.box = QBoxLayout(QBoxLayout.LeftToRight, self)
        self.box.setContentsMargins(0, 0, 0, 0)
        self.box.setSpacing(spacing + 4)
        self.box.addLayout(self.left)
        self.box.addStretch()
        self.box.addLayout(self.right)
        self.setMinimumWidth(1)  # let the parent squeeze it; resizeEvent then stacks the groups

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        wanted = QBoxLayout.TopToBottom if event.size().width() < self.breakpoint else QBoxLayout.LeftToRight
        if self.box.direction() != wanted:
            self.box.setDirection(wanted)


# --- Report visuals ---------------------------------------------------------------------

class Card(QFrame):
    def __init__(self, parent: QWidget | None = None, padding: int = 20, spacing: int = 12):
        super().__init__(parent)
        self.setObjectName("Card")
        self.body = QVBoxLayout(self)
        self.body.setContentsMargins(padding, padding, padding, padding)
        self.body.setSpacing(spacing)


class _Clickable(QFrame):
    """A frame that acts like a button: mouse click, or Enter/Space when it has keyboard focus."""
    clicked = Signal()

    def _make_clickable(self, name: str, tooltip: str) -> None:
        self.setCursor(Qt.PointingHandCursor)
        self.setFocusPolicy(Qt.StrongFocus)
        self.setToolTip(tooltip)
        self.setAccessibleName(name)
        self.setAccessibleDescription(tooltip)

    def mouseReleaseEvent(self, event) -> None:
        if event.button() == Qt.LeftButton and self.rect().contains(event.position().toPoint()):
            self.clicked.emit()
        super().mouseReleaseEvent(event)

    def keyPressEvent(self, event) -> None:
        if event.key() in (Qt.Key_Return, Qt.Key_Enter, Qt.Key_Space):
            self.clicked.emit()
            return
        super().keyPressEvent(event)


class Visual(QFrame):
    """Power BI style visual container: flat tile with a small title, optional subtitle and a body."""

    def __init__(self, title: str = "", subtitle: str = "", padding: int = 14):
        super().__init__()
        self.setObjectName("Visual")
        self.body = QVBoxLayout(self)
        self.body.setContentsMargins(padding, padding - 2, padding, padding)
        self.body.setSpacing(6)
        self.header = QHBoxLayout()
        self.header.setSpacing(8)
        self.title = QLabel(title)
        self.title.setObjectName("VisualTitle")
        self.header.addWidget(self.title)
        self.header.addStretch()
        self.body.addLayout(self.header)
        self.subtitle = QLabel(subtitle)
        self.subtitle.setObjectName("VisualSub")
        self.subtitle.setWordWrap(True)
        self.subtitle.setVisible(bool(subtitle))
        self.body.addWidget(self.subtitle)

    def set_subtitle(self, text: str) -> None:
        self.subtitle.setText(text)
        self.subtitle.setVisible(bool(text))


class MetricCard(_Clickable):
    """Power BI card visual: coloured accent strip, large value, category label underneath."""

    def __init__(self, label: str, tone: str, tokens: dict, tooltip: str = ""):
        super().__init__()
        self.setObjectName("Metric")
        self._make_clickable(label, tooltip)
        self.setMinimumHeight(118)
        self.setMinimumWidth(150)
        self.tone = tone
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        self.accent = QFrame()
        self.accent.setFixedHeight(4)
        outer.addWidget(self.accent)
        inner = QVBoxLayout()
        inner.setContentsMargins(16, 10, 16, 12)
        inner.setSpacing(2)
        self.value = QLabel("0")
        self.value.setObjectName("MetricValue")
        self.value.setAlignment(Qt.AlignCenter)
        self.label = QLabel(label)
        self.label.setObjectName("MetricLabel")
        self.label.setAlignment(Qt.AlignCenter)
        self.label.setWordWrap(True)
        self.hint = QLabel("")
        self.hint.setObjectName("MetricHint")
        self.hint.setAlignment(Qt.AlignCenter)
        self.hint.setWordWrap(True)
        inner.addStretch()
        inner.addWidget(self.value)
        inner.addWidget(self.label)
        inner.addWidget(self.hint)
        inner.addStretch()
        outer.addLayout(inner)
        self.apply_tokens(tokens)

    def apply_tokens(self, tokens: dict) -> None:
        self.accent.setStyleSheet(f"background:{tokens[self.tone]}; border-top-left-radius:4px;"
                                  "border-top-right-radius:4px;")

    def set(self, value: int | str, hint: str = "") -> None:
        self.value.setText(str(value))
        self.hint.setText(hint)
        self.setAccessibleDescription(f"{self.label.text()}: {value}. {hint}")


class BreakdownRow(_Clickable):
    """One line of a Power BI multi-row card: colour marker, label, hint and value; clickable for drill-through."""

    def __init__(self, label: str, tone: str, tokens: dict, tooltip: str = ""):
        super().__init__()
        self.setObjectName("BreakdownRow")
        self._make_clickable(label, tooltip)
        self.tone = tone
        lay = QHBoxLayout(self)
        lay.setContentsMargins(8, 6, 10, 6)
        lay.setSpacing(10)
        self.marker = QFrame()
        self.marker.setFixedSize(4, 30)
        text = QVBoxLayout()
        text.setSpacing(0)
        self.label = QLabel(label)
        self.label.setObjectName("BreakdownLabel")
        self.hint = QLabel("")
        self.hint.setObjectName("BreakdownHint")
        self.hint.setWordWrap(True)
        text.addWidget(self.label)
        text.addWidget(self.hint)
        self.value = QLabel("0")
        self.value.setObjectName("BreakdownValue")
        self.value.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        lay.addWidget(self.marker)
        lay.addLayout(text, 1)
        lay.addWidget(self.value)
        self.apply_tokens(tokens)

    def apply_tokens(self, tokens: dict) -> None:
        self.marker.setStyleSheet(f"background:{tokens[self.tone]}; border-radius:2px;")

    def set(self, value: int | str, hint: str = "") -> None:
        self.value.setText(str(value))
        self.hint.setText(hint)
        self.hint.setVisible(bool(hint))
        self.setAccessibleDescription(f"{self.label.text()}: {value}. {hint}")


class EmptyState(QWidget):
    def __init__(self, title: str, message: str):
        super().__init__()
        lay = QVBoxLayout(self)
        lay.setAlignment(Qt.AlignCenter)
        lay.setContentsMargins(24, 32, 24, 32)
        self.title = QLabel(title)
        self.title.setObjectName("SectionTitle")
        self.title.setAlignment(Qt.AlignCenter)
        self.message = QLabel(message)
        self.message.setObjectName("Muted")
        self.message.setAlignment(Qt.AlignCenter)
        self.message.setWordWrap(True)
        lay.addWidget(self.title)
        lay.addWidget(self.message)

    def set_text(self, title: str, message: str) -> None:
        self.title.setText(title)
        self.message.setText(message)


# --- Tables -----------------------------------------------------------------------------

@dataclass
class Column:
    header: str
    get: Callable[[Any], Any]
    kind: str = "text"            # text | date | int | pill
    tooltip: str = ""
    width: int = 120
    red_if_past: bool = False
    fmt: Callable[[Any], str] | None = None


RED_VALUES = {"Vacant", "Not Renewable", "Expired", "EQ Expired", "CERPAC Expired", "Overstay", "Expired unused"}


class RowTableModel(QAbstractTableModel):
    def __init__(self, columns: list[Column], tokens: dict, today_fn: Callable[[], date]):
        super().__init__()
        self.columns = columns
        self.rows: list[Any] = []
        self.tokens = tokens
        self.today_fn = today_fn
        self._search: list[str] | None = None  # lower-cased text of each row, built on first search

    def set_rows(self, rows: list[Any]) -> None:
        self.beginResetModel()
        self.rows = list(rows)
        self._search = None
        self.endResetModel()

    def row_at(self, r: int) -> Any:
        return self.rows[r]

    def search_text(self, r: int) -> str:
        if self._search is None:
            self._search = ["\u0001".join(self.display(row, c) for c in self.columns).lower() for row in self.rows]
        return self._search[r]

    def display(self, row: Any, col: Column) -> str:
        value = col.get(row)
        if col.fmt is not None:
            return col.fmt(value)
        if col.kind == "date":
            return fmt_date(value)
        if value is None or value == "":
            return "—"
        return str(value)

    def rowCount(self, parent=QModelIndex()) -> int:
        return 0 if parent.isValid() else len(self.rows)

    def columnCount(self, parent=QModelIndex()) -> int:
        return 0 if parent.isValid() else len(self.columns)

    def headerData(self, section, orientation, role=Qt.DisplayRole):
        if orientation != Qt.Horizontal:
            return None
        col = self.columns[section]
        if role == Qt.DisplayRole:
            return col.header
        if role == Qt.ToolTipRole:
            return col.tooltip or None
        if role == Qt.TextAlignmentRole:
            return int((Qt.AlignRight if col.kind == "int" else Qt.AlignLeft) | Qt.AlignVCenter)
        return None

    def data(self, index: QModelIndex, role=Qt.DisplayRole):
        if not index.isValid():
            return None
        col = self.columns[index.column()]
        row = self.rows[index.row()]
        if role in (Qt.DisplayRole, Qt.AccessibleTextRole):
            return self.display(row, col)
        value = col.get(row)
        if role == SORT_ROLE:
            if value is None or value == "":
                return float("inf") if col.kind in ("date", "int") else "~"
            return value.toordinal() if col.kind == "date" else value
        if role == KIND_ROLE:
            return col.kind
        if role == Qt.TextAlignmentRole:
            return int((Qt.AlignRight if col.kind == "int" else Qt.AlignLeft) | Qt.AlignVCenter)
        if role == Qt.ForegroundRole:
            if col.kind == "date" and col.red_if_past and value and value < self.today_fn():
                return QColor(self.tokens["red"])
            if value is None or value == "":
                return QColor(self.tokens["text_muted"])
            if col.kind == "text" and value in RED_VALUES:
                return QColor(self.tokens["red"])
        if role == Qt.ToolTipRole:
            if col.tooltip:
                return f"{col.header}: {self.display(row, col)}\n{col.tooltip}"
            if isinstance(value, str) and len(value) > 30:
                return value
        return None


class FilterProxy(QSortFilterProxyModel):
    def __init__(self):
        super().__init__()
        self.setSortRole(SORT_ROLE)
        self.setFilterCaseSensitivity(Qt.CaseInsensitive)
        self.text = ""
        self.column_filters: dict[int, tuple[str, ...]] = {}
        self.row_filters: dict[str, Callable[[Any], bool]] = {}  # named conditions on the row object

    def _refilter(self, change: Callable[[], None]) -> None:
        if hasattr(self, "beginFilterChange"):  # Qt 6.10+: invalidateFilter() is deprecated
            self.beginFilterChange()
            change()
            self.endFilterChange()
        else:
            change()
            self.invalidateFilter()

    def set_text(self, text: str) -> None:
        text = text.strip().lower()
        if text != self.text:
            self._refilter(lambda: setattr(self, "text", text))

    def set_column_filter(self, column: int, value) -> None:
        """`value` is one display value or a tuple of accepted values; empty clears the filter."""
        wanted = (tuple(value) if isinstance(value, (tuple, list)) else (value,)) if value else None
        if self.column_filters.get(column) == wanted:
            return

        def change():
            if wanted:
                self.column_filters[column] = wanted
            else:
                self.column_filters.pop(column, None)
        self._refilter(change)

    def set_row_filter(self, key: str, accept: Callable[[Any], bool] | None) -> None:
        """Keep only rows for which accept(row) is true; None removes the filter named `key`."""
        if accept is None and key not in self.row_filters:
            return

        def change():
            if accept is None:
                self.row_filters.pop(key, None)
            else:
                self.row_filters[key] = accept
        self._refilter(change)

    def filterAcceptsRow(self, source_row: int, source_parent: QModelIndex) -> bool:
        m = self.sourceModel()
        row = m.rows[source_row]
        for col, wanted in self.column_filters.items():
            if m.display(row, m.columns[col]) not in wanted:
                return False
        if not all(accept(row) for accept in self.row_filters.values()):
            return False
        return not self.text or self.text in m.search_text(source_row)

    def lessThan(self, left: QModelIndex, right: QModelIndex) -> bool:
        a, b = left.data(SORT_ROLE), right.data(SORT_ROLE)
        try:
            return a < b
        except TypeError:
            return str(a) < str(b)


class PillDelegate(QStyledItemDelegate):
    def __init__(self, tokens: dict, parent=None):
        super().__init__(parent)
        self.tokens = tokens

    def paint(self, painter: QPainter, option: QStyleOptionViewItem, index: QModelIndex) -> None:
        if index.data(KIND_ROLE) != "pill" or index.data() in (None, "—"):
            super().paint(painter, option, index)
            return
        opt = QStyleOptionViewItem(option)
        self.initStyleOption(opt, index)
        opt.text = ""
        opt.widget.style().drawControl(QStyle.CE_ItemViewItem, opt, painter, opt.widget)
        text = index.data()
        fg, bg = tone_colors(self.tokens, text)
        font = QFont(option.font)
        font.setPixelSize(12)
        font.setWeight(QFont.Weight.DemiBold)
        fm = QFontMetrics(font)
        h = 22
        w = min(fm.horizontalAdvance(text) + 26, option.rect.width() - 14)
        rect = QRectF(option.rect.x() + 10, option.rect.center().y() - h / 2 + 1, w, h)
        painter.save()
        painter.setRenderHint(QPainter.Antialiasing)
        painter.setPen(Qt.NoPen)
        painter.setBrush(QColor(bg))
        painter.drawRoundedRect(rect, h / 2, h / 2)
        painter.setBrush(QColor(fg))
        painter.drawEllipse(QRectF(rect.x() + 8, rect.center().y() - 3, 6, 6))
        painter.setPen(QPen(QColor(fg)))
        painter.setFont(font)
        painter.drawText(rect.adjusted(18, 0, -4, 0), Qt.AlignVCenter | Qt.AlignLeft,
                         fm.elidedText(text, Qt.ElideRight, int(rect.width()) - 22))
        painter.restore()

    def sizeHint(self, option, index) -> QSize:
        s = super().sizeHint(option, index)
        return QSize(s.width() + 30, max(s.height(), 44))


class DataTable(QTableView):
    """Sortable, filterable table. Enter/double-click opens a row (`activated`); Delete emits `delete_pressed`."""
    delete_pressed = Signal()

    def __init__(self, model: RowTableModel, tokens: dict, name: str = ""):
        super().__init__()
        self.source = model
        self.proxy = FilterProxy()
        self.proxy.setSourceModel(model)
        self.setModel(self.proxy)
        self.delegate = PillDelegate(tokens, self)
        self.setItemDelegate(self.delegate)
        self.setSortingEnabled(True)
        self.setAlternatingRowColors(True)
        self.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.setShowGrid(False)
        self.setWordWrap(False)
        self.setMouseTracking(True)
        self.setTabKeyNavigation(False)  # Tab moves to the next control, arrows move between rows
        self.setHorizontalScrollMode(QAbstractItemView.ScrollPerPixel)
        self.setVerticalScrollMode(QAbstractItemView.ScrollPerPixel)
        if name:
            self.setAccessibleName(name)
        self.verticalHeader().setVisible(False)
        self.verticalHeader().setDefaultSectionSize(44)
        hh = self.horizontalHeader()
        hh.setHighlightSections(False)
        hh.setDefaultAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        hh.setSectionResizeMode(QHeaderView.Interactive)
        hh.setStretchLastSection(True)
        hh.setMinimumHeight(40)
        for i, c in enumerate(model.columns):
            self.setColumnWidth(i, c.width)
        self.sortByColumn(0, Qt.AscendingOrder)

    def keyPressEvent(self, event) -> None:
        if event.key() == Qt.Key_Delete and self.selectionModel().hasSelection():
            self.delete_pressed.emit()
            return
        if event.key() in (Qt.Key_Return, Qt.Key_Enter) and self.currentIndex().isValid():
            self.activated.emit(self.currentIndex())
            return
        super().keyPressEvent(event)

    def set_tokens(self, tokens: dict) -> None:
        self.delegate.tokens = tokens
        self.source.tokens = tokens
        self.viewport().update()

    def selected_rows(self) -> list[Any]:
        rows = {self.proxy.mapToSource(i).row() for i in self.selectionModel().selectedRows()}
        return [self.source.row_at(r) for r in sorted(rows)]
