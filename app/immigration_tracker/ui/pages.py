"""Application pages: Dashboard, EQ Positions, CERPAC, TWP, Business Visa, Milestones, Activity History, Data & Settings."""
from __future__ import annotations

import html
import os
import sqlite3
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Callable

from PySide6.QtCharts import (QBarCategoryAxis, QBarSeries, QBarSet, QChart, QChartView,
                              QHorizontalStackedBarSeries, QLegend, QPieSeries, QValueAxis)
from PySide6.QtCore import QMargins, Qt, QUrl, Signal
from PySide6.QtGui import QColor, QCursor, QDesktopServices, QFont, QPainter, QPen
from PySide6.QtWidgets import (QApplication, QButtonGroup, QComboBox, QFileDialog, QFrame, QGridLayout, QHBoxLayout,
                               QCheckBox, QInputDialog, QLabel, QLineEdit, QMessageBox, QPushButton, QScrollArea, QSpinBox,
                               QStackedLayout, QTabWidget, QToolTip, QVBoxLayout, QWidget)

from .. import notifications as N
from .. import rules as R
from ..db import (ACTION_STATUSES, ITEM_CERPAC, ITEM_CLIENT, ITEM_EQ, ITEM_MEMBER, ITEM_MILESTONE, ITEM_PERMIT,
                  ROLES,
                  STATUS_DONE, STATUS_IN_PROGRESS, STATUS_NOT_STARTED, Cerpac, EQPosition, Permit)
from ..excel_io import ImportFailed, export_workbook, import_workbook
from ..notifications import matter_key
from ..reimport import CERPAC, NEW, NOT_IN_FILE, UNCHANGED, UPDATED, apply_import, plan_import
from ..services import TILE_GROUPS, CerpacRow, EQRow, PermitRow, TrackerService
from .dialogs import (CerpacDialog, ClientDialog, DepartureDialog, EQDialog, FmiUpdateDialog, PermitDialog,
                      TeamMemberDialog)
from .theme import STATUS_TONE
from .widgets import (ROLE_HELP, BreakdownRow, Card, Column, DataTable, EmptyState, MetricCard, ResponsiveGrid,
                      RowTableModel, SplitBar, Visual, debounced, plural)


def _shelf(v) -> str:
    if v == "":
        return "—"
    return "Expired" if v is None else str(v)


def _title(text: str, obj: str = "CardTitle") -> QLabel:
    lbl = QLabel(text)
    lbl.setObjectName(obj)
    return lbl


def _muted(text: str) -> QLabel:
    lbl = QLabel(text)
    lbl.setObjectName("Muted")
    lbl.setWordWrap(True)
    return lbl


class Page(QWidget):
    title = ""
    subtitle = ""
    has_search = False      # pages that use the search box in the top bar
    data_changed = Signal()
    message = Signal(str)   # short confirmation shown in the status bar ("2 records deleted")

    def __init__(self, svc: TrackerService, tokens: dict):
        super().__init__()
        self.svc = svc
        self.tokens = tokens

    def refresh(self) -> None: ...

    def set_search(self, text: str) -> None: ...

    def set_tokens(self, tokens: dict) -> None:
        self.tokens = tokens

    def require_client(self, action: str) -> int | None:
        """The client new records go to; in the 'All clients' view, ask the user to pick one first."""
        if self.svc.client_id is None:
            QMessageBox.information(self, "Choose a client first",
                                    f"You are viewing all clients. To {action}, choose the client in the "
                                    "Client dropdown at the top of the sidebar.")
        return self.svc.client_id

    def shared_block(self, client_ids) -> bool:
        """True (after explaining) when any of these clients is kept in a shared Excel tracker: its records are
        changed in Excel, never in the app, so everyone keeps seeing the same data."""
        from .. import shared as S
        linked = [(cid, path) for cid in dict.fromkeys(client_ids) if (path := S.shared_path(self.svc.db, cid))]
        if not linked:
            return False
        cid, path = linked[0]
        box = QMessageBox(
            QMessageBox.Information, "Change this in the shared tracker",
            f"{self.svc.client_name(cid)} uses a shared Excel tracker, so everyone works from the same data:\n\n"
            f"{path}\n\nMake the change in Excel: add, edit or delete the row, or set its Action status "
            "(Not started, In progress or Done). The app picks up the change within a minute of OneDrive syncing it.",
            parent=self)
        open_btn = box.addButton("Open shared tracker", QMessageBox.AcceptRole)
        box.addButton(QMessageBox.Close)
        box.exec()
        if box.clickedButton() is open_btn:
            open_shared(path)
        return True


def open_shared(path) -> None:
    """Open the shared workbook in Excel (it co-authors with everyone else who has it open)."""
    QDesktopServices.openUrl(QUrl.fromLocalFile(str(path)))


def _client_of(row) -> int | None:
    rec = getattr(row, "rec", row)
    return getattr(rec, "client_id", None)


def _client_column(svc) -> Column:
    return Column("Client", lambda r: svc.client_name(_client_of(r)), width=170,
                  tooltip="The client this record belongs to")


# --- Dashboard --------------------------------------------------------------

SLICER_TYPES = [("All", "")] + [(s, s) for s in R.SOURCES]
# Every register keeps one colour across the charts and the Type pills.
SOURCE_TONE = {R.SRC_EQ: "chart1", R.SRC_CERPAC: "purple", R.SRC_TWP: "teal", R.SRC_BV: "pink"}
WINDOW_CHOICES = [30, 60, 90, 180, 365]


# Dashboard headline cards (key, label in Preferences). The All / EQ / CERPAC views show the ones ticked in
# Data & Settings → Preferences; the TWP / business visa views always show PERMIT_CARDS.
DASHBOARD_CARDS = [("records", "Records tracked"), ("actions", "Action required"), ("expired", "Expired / overstay"),
                   ("due", "Milestones in window"), ("vacant", "Vacant (EQ positions without an expat)"),
                   ("health", "On track")]
PERMIT_CARDS = ("records", "actions", "expired", "due", "in_country", "health")


def dashboard_cards(db) -> tuple[str, ...]:
    chosen = {k.strip() for k in db.get_setting("dashboard_cards").split(",")}
    return tuple(k for k, _ in DASHBOARD_CARDS if k in chosen) or ("records",)


def _chart_view(min_height: int, name: str = "") -> QChartView:
    view = QChartView()
    view.setRenderHint(QPainter.Antialiasing)
    view.setBackgroundBrush(Qt.transparent)
    view.setFixedHeight(min_height)  # charts otherwise grow to fill the scroll area and push content down
    view.setAccessibleName(name)
    return view


def _show_tip(text: str) -> None:
    QToolTip.showText(QCursor.pos(), text)


class DashboardPage(Page):
    """Power BI style report: header with slicers, card visuals, charts, multi-row cards and table visuals."""
    title = "Dashboard"
    subtitle = "Report view · use the slicers to filter, hover for details, click any visual to drill through"
    navigate = Signal(str, object)  # page key, {filter key: value, "search": text}

    def __init__(self, svc, tokens):
        super().__init__(svc, tokens)
        self._type = ""
        self._window_choice: int | None = None
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        inner = QWidget()
        inner.setObjectName("Canvas")
        self.scroll.setWidget(inner)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.addWidget(self.scroll)

        page = QVBoxLayout(inner)
        page.setContentsMargins(20, 16, 20, 20)
        page.setSpacing(12)
        page.addWidget(self._build_header())
        self.welcome = self._build_welcome()
        page.addWidget(self.welcome)
        self.report = QWidget()
        lay = QVBoxLayout(self.report)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(12)
        page.addWidget(self.report)
        page.addStretch()  # keeps the header compact when the welcome panel is shown instead of the report

        # Card visuals, reflowing into balanced rows on narrower windows. In the All / EQ / CERPAC views the user
        # picks the cards in Data & Settings → Preferences (default: all but Expired); the TWP / business visa views
        # always show their own set, with "In country" instead of "Vacant".
        self.metric_grid = ResponsiveGrid(min_width=165)
        self.metrics: dict[str, MetricCard] = {}
        for key, label, tone, tip in (
            ("records", "Records tracked", "chart1", "EQ positions, CERPACs, TWPs and business visas tracked (each in its own register)"),
            ("actions", "Action required", "red", "Records past a notification, blackout, departure or expiry trigger"),
            ("expired", "Expired / overstay", "orange", "Expired EQs and CERPACs, unused TWPs and visas that expired, and overstays, in scope"),
            ("due", "Milestones in window", "amber", "Milestones falling inside the selected window"),
            ("vacant", "Vacant", "grey", "EQ positions without an expat"),
            ("in_country", "In country", "teal", "TWP / business visa holders who have arrived and have no departure recorded"),
            ("health", "On track", "green", "EQ positions On Track, CERPACs Valid, TWP / visa holders in country or awaiting arrival; departed holders are not counted. With the Type slicer, only that register counts"),
        ):
            card = MetricCard(label, tone, tokens, tip + ". Click to drill through.")
            card.clicked.connect(lambda k=key: self._open_metric(k))
            self.metrics[key] = card
            self.metric_grid.add(card)
        self._show_cards()
        lay.addWidget(self.metric_grid)

        # Column chart + action donut
        self.chart_grid = ResponsiveGrid(min_width=360)
        self.bar_card = Visual("Expiries by month", "Next 24 months · hover over a column to see the count")
        self.bar_view = _chart_view(300, "Expiries by month")
        self.bar_card.body.addWidget(self.bar_view)
        self.type_card = Visual("Action required by type", "Click a slice to filter the report")
        self.type_view = _chart_view(300, "Action required by type")
        self.type_card.body.addWidget(self.type_view)
        self.chart_grid.add(self.bar_card, 2)
        self.chart_grid.add(self.type_card, 1)
        lay.addWidget(self.chart_grid)

        # Status visuals
        self.status_grid = ResponsiveGrid(min_width=360)
        self.pie_card = Visual("EQ status", "Click a slice to open those EQ positions")
        self.pie_view = _chart_view(260, "EQ status")
        self.pie_card.body.addWidget(self.pie_view)
        self.cerpac_card = Visual("CERPAC status", "Click a bar to open those CERPACs")
        self.cerpac_view = _chart_view(260, "CERPAC status")
        self.cerpac_card.body.addWidget(self.cerpac_view)
        for w in (self.pie_card, self.cerpac_card):
            self.status_grid.add(w)
        self.permit_cards: dict[str, Visual] = {}
        self.permit_views: dict[str, QChartView] = {}
        for p in R.PERMIT_TYPES:
            card = Visual(f"{p.short} status", "Click a bar to open those records")
            view = _chart_view(290, f"{p.short} status")
            card.body.addWidget(view)
            self.permit_cards[p.source], self.permit_views[p.source] = card, view
            self.status_grid.add(card)
        lay.addWidget(self.status_grid)

        self.dep_card = Visual("Expected departures by week",
                               "Next 16 weeks · TWP arrival + 90 days, business visa arrival + 30 days")
        self.dep_view = _chart_view(260, "Expected departures by week")
        self.dep_card.body.addWidget(self.dep_view)
        lay.addWidget(self.dep_card)

        # Multi-row cards, grouped so EQ and CERPAC figures are never mixed.
        self.group_grid = ResponsiveGrid(min_width=360)
        self.kpis: dict[str, BreakdownRow] = {}
        self._tile_targets: dict[str, tuple[str, dict]] = {}
        self._groups: dict[str, Visual] = {}
        for key, name, hint in TILE_GROUPS:
            v = Visual(name, hint)
            self._groups[key] = v
            self.group_grid.add(v)
        for t in svc.tiles():
            item = BreakdownRow(t.title, t.tone, tokens, t.tooltip)
            item.clicked.connect(lambda k=t.key: self._open_tile(k))
            self.kpis[t.key] = item
            self._groups[t.group].body.addWidget(item)
        for v in self._groups.values():
            v.body.addStretch()
        lay.addWidget(self.group_grid)

        # Table visual: action required
        self.actions_card = Visual("Action required",
                                   "Soonest expiry first · double-click a row (or press Enter) to open the record")
        self.actions_badge = QLabel()
        self.actions_badge.setObjectName("Badge")
        self.actions_card.header.insertWidget(1, self.actions_badge)
        self.actions_model = RowTableModel([_client_column(svc)] + _action_columns(svc), tokens, lambda: svc.today)
        self.actions_table = DataTable(self.actions_model, tokens, "Action required")
        self.actions_table.setMinimumHeight(380)
        self.actions_table.activated.connect(self._open_action)
        self.actions_empty = EmptyState("All clear", "Nothing in scope needs action today.")
        self.actions_card.body.addWidget(self.actions_table)
        self.actions_card.body.addWidget(self.actions_empty)
        lay.addWidget(self.actions_card)

        # Table visual: upcoming milestones
        self.ms_card = Visual("Upcoming milestones")
        view_all = QPushButton("View all milestones")
        view_all.setObjectName("Ghost")
        view_all.setCursor(Qt.PointingHandCursor)
        view_all.clicked.connect(self._open_milestones)
        self.ms_card.header.addWidget(view_all)
        self.ms_model = RowTableModel([_client_column(svc)] + _event_columns(svc), tokens, lambda: svc.today)
        self.ms_table = DataTable(self.ms_model, tokens, "Upcoming milestones")
        self.ms_table.setMinimumHeight(320)
        self.ms_empty = EmptyState("Nothing coming up", "No milestones in scope fall within the selected window.")
        self.ms_card.body.addWidget(self.ms_table)
        self.ms_card.body.addWidget(self.ms_empty)
        lay.addWidget(self.ms_card)

    def _build_welcome(self) -> QWidget:
        """First-run panel shown instead of an empty report."""
        box = QWidget()
        box.setObjectName("Welcome")
        box.setAttribute(Qt.WA_StyledBackground, True)
        lay = QVBoxLayout(box)
        lay.setContentsMargins(32, 28, 32, 32)
        lay.setSpacing(16)
        lay.addWidget(_title("Welcome to Immigration Tracker", "WelcomeTitle"))
        self.welcome_text = _muted("")
        lay.addWidget(self.welcome_text)
        steps = (
            ("1", "Add your client", "Create the client and add its team: an Owner, then any Managers and "
                                     "Partners for escalations.", "Open Clients", ("data", {"tab": "Clients"})),
            ("2", "Import your Excel tracker", "Load the EQ & CERPAC, TWP and Business Visa sheets. You'll see a summary "
                                               "and any rows that need attention.", "Import workbook",
             ("data", {"tab": "Import & backups"})),
            ("3", "Set up email notifications", "Choose Outlook or SMTP, send a test email and install the "
                                                "background check.", "Open Notifications", ("data", {"tab": "Notifications"})),
        )
        for num, title, text, button, target in steps:
            row = QHBoxLayout()
            row.setSpacing(16)
            n = QLabel(num)
            n.setObjectName("StepNumber")
            n.setAlignment(Qt.AlignCenter)
            row.addWidget(n, 0, Qt.AlignTop)
            col = QVBoxLayout()
            col.setSpacing(2)
            col.addWidget(_title(title, "StepTitle"))
            col.addWidget(_muted(text))
            row.addLayout(col, 1)
            b = QPushButton(button)
            b.setObjectName("Primary" if num == "1" else "")
            b.setCursor(Qt.PointingHandCursor)
            b.clicked.connect(lambda _=False, t=target: self.navigate.emit(*t))
            row.addWidget(b, 0, Qt.AlignVCenter)
            lay.addLayout(row)
        lay.addWidget(_muted("You can also add records one by one on the EQ Positions, CERPAC, TWP and Business Visa pages."))
        return box

    # --- header & slicers ---------------------------------------------------------

    def _build_header(self) -> QWidget:
        header = QWidget()
        header.setObjectName("ReportHeader")
        header.setAttribute(Qt.WA_StyledBackground, True)
        outer = QVBoxLayout(header)
        outer.setContentsMargins(20, 14, 20, 14)
        split = SplitBar(breakpoint=820, spacing=24)  # slicers move under the title on narrow windows
        outer.addWidget(split)
        titles = QVBoxLayout()
        titles.setSpacing(2)
        titles.addWidget(_title("Immigration compliance report", "ReportTitle"))
        self.report_sub = QLabel()
        self.report_sub.setObjectName("ReportSub")
        self.report_sub.setWordWrap(True)
        titles.addWidget(self.report_sub)
        split.left.addLayout(titles)
        h = split.right

        type_box = QVBoxLayout()
        type_box.setSpacing(4)
        type_box.addWidget(_title("TYPE", "SlicerLabel"))
        buttons = QHBoxLayout()
        buttons.setSpacing(0)
        self.slicer = QButtonGroup(self)
        self.slicer.setExclusive(True)
        self.slicer_buttons: dict[str, QPushButton] = {}
        for label, value in SLICER_TYPES:
            b = QPushButton(label)
            b.setObjectName("Slicer")
            b.setCheckable(True)
            b.setCursor(Qt.PointingHandCursor)
            b.setChecked(value == "")
            b.clicked.connect(lambda _=False, v=value: self.set_type(v))
            self.slicer.addButton(b)
            self.slicer_buttons[value] = b
            buttons.addWidget(b)
        type_box.addLayout(buttons)
        h.addLayout(type_box)

        win_box = QVBoxLayout()
        win_box.setSpacing(4)
        win_box.addWidget(_title("MILESTONE WINDOW", "SlicerLabel"))
        self.window_combo = QComboBox()
        self.window_combo.setMinimumWidth(130)
        self.window_combo.currentIndexChanged.connect(self._window_changed)
        win_box.addWidget(self.window_combo)
        h.addLayout(win_box)
        return header

    def set_type(self, value: str) -> None:
        self._type = value
        self.slicer_buttons[value].setChecked(True)
        self.refresh()

    def _window_changed(self) -> None:
        if self.window_combo.signalsBlocked():
            return
        self._window_choice = self.window_combo.currentData()
        self.refresh()

    def _window(self) -> int:
        if self._window_choice:
            return self._window_choice
        return int(self.svc.db.get_setting("alert_window_days") or 90)

    def _sync_window_combo(self) -> None:
        window = self._window()
        choices = sorted(set(WINDOW_CHOICES) | {window})
        self.window_combo.blockSignals(True)
        self.window_combo.clear()
        for d in choices:
            self.window_combo.addItem(f"Next {d} days", d)
        self.window_combo.setCurrentIndex(choices.index(window))
        self.window_combo.blockSignals(False)

    def _in_scope(self, source: str) -> bool:
        return not self._type or self._type == source

    # --- drill-through -------------------------------------------------------------

    def _open_tile(self, key: str) -> None:
        page, filters = self._tile_targets[key]
        self.navigate.emit(page, dict(filters))

    def _open_action(self, index) -> None:
        item = self.actions_table.source.row_at(self.actions_table.proxy.mapToSource(index).row())
        self.navigate.emit(item.page, {"search": item.search})

    def _open_milestones(self) -> None:
        """The Milestones page, limited to the register chosen in the Type slicer."""
        self.navigate.emit("alerts", {"type": self._type, "state": (R.STATE_DUE, R.STATE_UPCOMING)}
                           if self._type else {})

    def _show_cards(self) -> None:
        """Show the headline cards for the current view; the others widen to fill the row."""
        shown = PERMIT_CARDS if self._type in R.PERMITS else dashboard_cards(self.svc.db)
        if getattr(self, "_cards_shown", None) != shown:
            self._cards_shown = shown
            for key, c in self.metrics.items():
                c.setVisible(key in shown)
            self.metric_grid.refresh_layout()

    def _open_metric(self, key: str) -> None:
        if key == "actions":
            self.scroll.ensureWidgetVisible(self.actions_card)
            return
        if key == "due":
            self._open_milestones()
            return
        if key == "in_country" and self._type in R.PERMITS:
            self.navigate.emit(R.PAGE_OF[self._type], {"status": R.PERMIT_PRESENT})
            return
        source = R.SRC_EQ if key == "vacant" else self._type or R.SRC_EQ
        bad, good = {R.SRC_EQ: (R.ST_EXPIRED, R.ST_OK), R.SRC_CERPAC: (R.CERPAC_EXPIRED, R.CERPAC_VALID)}.get(
            source, (R.PERMIT_BAD, R.PERMIT_GOOD))
        status = {"expired": bad, "health": good, "vacant": R.VACANT}.get(key)
        self.navigate.emit(R.PAGE_OF[source], {"status": status} if status else {})

    # --- refresh -------------------------------------------------------------------

    def refresh(self) -> None:
        svc = self.svc
        self._sync_window_combo()
        window = self._window()
        n_clients = len(svc.db.clients())
        scope = (svc.client_name(svc.client_id) if svc.client_id
                 else (f"All clients ({n_clients})" if n_clients else "No clients yet"))
        counts = {R.SRC_EQ: plural(len(svc.eq_rows), "EQ position"), R.SRC_CERPAC: plural(len(svc.cerpac_rows), "CERPAC"),
                  **{p.source: plural(len(svc.permit_rows[p.source]), p.short) for p in R.PERMIT_TYPES}}
        if self._type in R.PERMITS:  # TWPs and business visas have nothing to do with the other registers
            counts = {self._type: counts[self._type]}
        self.report_sub.setText(f"{scope} · data as of {svc.today:%d %b %Y} · " + " · ".join(counts.values()))

        # First run (or a client with no records yet): guide the user instead of showing an empty report.
        empty = not svc.has_records
        self.welcome.setVisible(empty)
        self.report.setVisible(not empty)
        for b in self.slicer_buttons.values():
            b.setEnabled(not empty)
        self.window_combo.setEnabled(not empty)
        if empty:
            self.welcome_text.setText(
                f"{scope} has no records yet. Three steps get you started:"
                if svc.client_id else "There's no data yet. Three steps get you started:")
            return

        for t in svc.tiles():
            item = self.kpis[t.key]
            item.set(t.count, t.hint)
            item.setToolTip(f"{t.tooltip}. Click to open the list.")
            self._tile_targets[t.key] = (t.page, t.filters)
        for source, key in R.PAGE_OF.items():
            self._groups[key].setVisible(self._in_scope(source))
        self.group_grid.refresh_layout()

        all_items = svc.action_items()
        items = [a for a in all_items if self._in_scope(a.source)]
        self.actions_model.set_rows(all_items)
        self.actions_table.proxy.set_column_filter(1, self._type)
        self.actions_table.sortByColumn(5, Qt.AscendingOrder)
        self.actions_table.setColumnHidden(0, svc.client_id is not None)
        self.actions_table.setColumnHidden(3, self._type in R.PERMITS)  # no EQ position
        self.actions_badge.setText(str(len(items)))
        self.actions_badge.setVisible(bool(items))
        self.actions_table.setVisible(bool(items))
        self.actions_empty.setVisible(not items)

        all_events = svc.upcoming_events(window)
        events = [e for e in all_events if self._in_scope(e.source)]
        self.ms_card.title.setText(f"Upcoming milestones · next {window} days")
        self.ms_model.set_rows(all_events)
        self.ms_table.proxy.set_column_filter(3, self._type)
        self.ms_table.sortByColumn(1, Qt.AscendingOrder)
        self.ms_table.setColumnHidden(0, svc.client_id is not None)
        self.ms_table.setColumnHidden(5, self._type in R.PERMITS)
        self.ms_table.setVisible(bool(events))
        self.ms_empty.setVisible(not events)

        self._update_metrics(items, events)
        self._bar_chart()
        self._type_chart(items if self._type in R.PERMITS else all_items)
        self.pie_card.setVisible(self._in_scope(R.SRC_EQ))
        self.cerpac_card.setVisible(self._in_scope(R.SRC_CERPAC))
        for source, card in self.permit_cards.items():
            card.setVisible(self._in_scope(source))
        self.dep_card.setVisible(any(self._in_scope(s) for s in R.PERMITS))
        self.status_grid.refresh_layout()
        self._pie_chart()
        self._status_bars(self.cerpac_view, self.cerpac_card, "CERPAC records", R.CERPAC_STATUSES,
                          [r.calc.status for r in self.svc.cerpac_rows], "cerpac")
        for p in R.PERMIT_TYPES:
            self._status_bars(self.permit_views[p.source], self.permit_cards[p.source], f"{p.short} records",
                              R.PERMIT_STATUSES, [r.calc.status for r in self.svc.permit_rows[p.source]], p.page)
        self._departure_chart()

    def _update_metrics(self, items, events) -> None:
        eq, cp = self.svc.eq_rows, self.svc.cerpac_rows
        n = len(eq)
        in_eq, in_cp = self._in_scope(R.SRC_EQ), self._in_scope(R.SRC_CERPAC)
        permits = {s: rows for s, rows in self.svc.permit_rows.items() if self._in_scope(s)}
        totals = {R.SRC_EQ: n if in_eq else 0, R.SRC_CERPAC: len(cp) if in_cp else 0,
                  **{s: len(rows) for s, rows in permits.items()}}
        self.metrics["records"].set(sum(totals.values()), " · ".join(f"{v} {s}" for s, v in totals.items() if v)
                                    or "No records")

        by_type = {s: sum(1 for a in items if a.source == s) for s in R.SOURCES}
        self.metrics["actions"].set(len(items), " · ".join(f"{v} {k}" for k, v in by_type.items() if v)
                                    or "Nothing to action")

        exp = {
            R.SRC_EQ: sum(1 for r in eq if r.calc.status == R.ST_EXPIRED) if self._in_scope(R.SRC_EQ) else 0,
            R.SRC_CERPAC: sum(1 for r in cp if r.calc.status == R.CERPAC_EXPIRED) if in_cp else 0,
            **{s: sum(1 for r in rows if r.calc.status in R.PERMIT_BAD) for s, rows in permits.items()},
        }
        self.metrics["expired"].set(sum(exp.values()), " · ".join(f"{v} {k}" for k, v in exp.items() if v)
                                    or "None expired")

        self.metrics["due"].set(len(events), f"Next {self._window()} days")
        # Which cards: the TWP / business visa views have a fixed set; the All / EQ / CERPAC views show the cards
        # chosen in Preferences. Hidden cards leave no gap: the others widen to fill the row.
        ptype, card = R.PERMITS.get(self._type), self.metrics["in_country"]
        self._show_cards()
        self.metrics["vacant"].set(sum(1 for r in eq if r.calc.vacant), f"of {plural(n, 'EQ position')}")
        if ptype:
            rows = self.svc.permit_rows[self._type]
            card.setToolTip(f"{ptype.short} holders who have arrived and have no departure recorded. "
                            "Click to drill through.")
            card.set(sum(1 for r in rows if r.calc.status in R.PERMIT_PRESENT), f"of {plural(len(rows), ptype.short)}")

        # On track, within the slicer's scope; departed TWP / visa holders are finished, so not counted.
        active = [r for rows in permits.values() for r in rows if r.calc.status != R.PT_DEPARTED]
        good = ((sum(1 for r in eq if r.calc.status == R.ST_OK) if in_eq else 0)
                + (sum(1 for r in cp if r.calc.status == R.CERPAC_VALID) if in_cp else 0)
                + sum(1 for r in active if r.calc.status in R.PERMIT_GOOD and not r.calc.conflict))
        total = totals[R.SRC_EQ] + totals[R.SRC_CERPAC] + len(active)
        noun = {R.SRC_EQ: "EQ position", R.SRC_CERPAC: "CERPAC"}.get(self._type, "record")
        self.metrics["health"].set(f"{round(100 * good / total) if total else 0}%", f"{good} of {plural(total, noun)}")

    # --- charts --------------------------------------------------------------------

    def _style_chart(self, chart: QChart, legend_at=Qt.AlignTop) -> None:
        t = self.tokens
        chart.setBackgroundVisible(False)
        chart.setPlotAreaBackgroundVisible(False)
        chart.setMargins(QMargins(0, 0, 0, 0))
        chart.layout().setContentsMargins(0, 0, 0, 0)
        chart.setAnimationOptions(QChart.SeriesAnimations)
        chart.setAnimationDuration(350)
        legend = chart.legend()
        legend.setAlignment(legend_at)
        legend.setMarkerShape(QLegend.MarkerShapeCircle)
        legend.setLabelColor(QColor(t["text_muted"]))
        f = QFont()
        f.setPointSize(9)
        legend.setFont(f)

    def _style_axes(self, *axes) -> None:
        t = self.tokens
        f = QFont()
        f.setPointSize(8)
        grid = QPen(QColor(t["border"]))
        grid.setStyle(Qt.DashLine)
        for axis in axes:
            axis.setLabelsColor(QColor(t["text_muted"]))
            axis.setLabelsFont(f)
            axis.setGridLinePen(grid)
            axis.setLinePenColor(QColor(t["border"]))

    @staticmethod
    def _set_chart(view: QChartView, chart: QChart) -> None:
        old = view.chart()
        view.setChart(chart)
        if old is not None and old is not chart:
            old.deleteLater()

    def _value_axis(self, peak: int) -> QValueAxis:
        ay = QValueAxis()
        ay.setRange(0, peak + 1)
        ay.setTickCount(min(peak + 2, 6))
        ay.setLabelFormat("%d")
        return ay

    def _bar_chart(self) -> None:
        data = self.svc.expiries_by_month(24)
        self._columns(self.bar_view, [d[0] for d in data],
                      [(s, f"{s} expiry", [d[i] for d in data]) for i, s in enumerate(R.SOURCES, start=1)])

    def _departure_chart(self) -> None:
        self.dep_card.set_subtitle("Next 16 weeks · " + ", ".join(
            f"{p.short} arrival + {p.stay_days} days" for p in R.PERMIT_TYPES if self._in_scope(p.source)))
        data = self.svc.departures_by_week(16)
        self._columns(self.dep_view, [d[0] for d in data],
                      [(p.source, f"{p.short} departure", [d[i] for d in data])
                       for i, p in enumerate(R.PERMIT_TYPES, start=1)], "Week of ")

    def _columns(self, view: QChartView, labels: list[str], all_series: list[tuple[str, str, list[int]]],
                 tip: str = "") -> None:
        """Column chart with one series per register in scope: [(source, name, values)]."""
        series = QBarSeries()
        series.setBarWidth(0.75)
        peak = 1
        for src, name, values in all_series:
            if not self._in_scope(src):
                continue
            color = self.tokens[SOURCE_TONE[src]]
            s = QBarSet(name)
            s.append(values)
            s.setColor(QColor(color))
            s.setBorderColor(QColor(color))
            s.hovered.connect(lambda on, i, n=name, v=values: on and _show_tip(f"{tip}{labels[i]}\n{n}: {v[i]}"))
            series.append(s)
            peak = max([peak] + values)
        chart = QChart()
        chart.addSeries(series)
        self._style_chart(chart)
        ax = QBarCategoryAxis()
        ax.append(labels)
        ay = self._value_axis(peak)
        self._style_axes(ax, ay)
        ax.setGridLineVisible(False)
        ax.setTruncateLabels(False)
        ax.setLabelsAngle(-45)
        chart.addAxis(ax, Qt.AlignBottom)
        chart.addAxis(ay, Qt.AlignLeft)
        series.attachAxis(ax)
        series.attachAxis(ay)
        self._set_chart(view, chart)

    def _donut(self, view: QChartView, card: Visual, counts: list[tuple[str, int, str]], noun: str,
               on_click, legend_at=Qt.AlignRight) -> None:
        """counts: [(label, value, colour)]; on_click(label) is the drill-through for a slice."""
        t = self.tokens
        total = sum(v for _, v, _ in counts)
        card.set_subtitle(f"{total} {noun} · click a slice to drill through" if total else f"No {noun} yet")
        series = QPieSeries()
        series.setHoleSize(0.6)
        series.setPieSize(0.85)
        for label, value, color in counts:
            if not value:
                continue
            pct = round(100 * value / total)
            sl = series.append(f"{label}  {value}", value)  # the percentage is in the hover tooltip
            sl.setColor(QColor(color))
            sl.setBorderColor(QColor(t["surface"]))
            sl.setBorderWidth(2)
            sl.hovered.connect(lambda on, s=sl, txt=f"{label}: {value} of {total} ({pct}%)":
                               (s.setExploded(on), on and _show_tip(txt)))
            sl.clicked.connect(lambda lbl=label: on_click(lbl))
        chart = QChart()
        chart.addSeries(series)
        self._style_chart(chart, legend_at)
        self._set_chart(view, chart)

    def _type_chart(self, items) -> None:
        t = self.tokens
        ptype = R.PERMITS.get(self._type)
        self.type_card.title.setText(f"{ptype.short} action required" if ptype else "Action required by type")
        if ptype:  # only this register, by status
            statuses = [s for s in R.PERMIT_STATUSES + [R.PT_CONFLICT] if any(a.status == s for a in items)]
            self._donut(self.type_view, self.type_card,
                        [(s, sum(1 for a in items if a.status == s), t[STATUS_TONE[s]]) for s in statuses],
                        "records need action", lambda s: self.navigate.emit(ptype.page, {"status": s}))
            if not items:
                self.type_card.set_subtitle("Nothing needs action")
            return
        colors = {s: t[tone] for s, tone in SOURCE_TONE.items()}
        counts = [(s, sum(1 for a in items if a.source == s), colors[s]) for s in colors]
        self._donut(self.type_view, self.type_card, counts, "records need action",
                    lambda s: self.set_type("" if self._type == s else s))
        if self._type:
            for sl in self.type_view.chart().series()[0].slices():
                sl.setExploded(sl.label().startswith(self._type + " "))

    def _pie_chart(self) -> None:
        t = self.tokens
        counts = [(s, sum(1 for r in self.svc.eq_rows if r.calc.status == s), t[STATUS_TONE.get(s, "grey")])
                  for s in R.EQ_STATUSES]
        self._donut(self.pie_view, self.pie_card, counts, "EQ positions",
                    lambda s: self.navigate.emit("eq", {"status": s}))

    def _status_bars(self, view: QChartView, card: Visual, noun: str, statuses: list[str], values: list[str],
                     page: str) -> None:
        """Horizontal bars: how many records have each status; a bar opens them on `page`."""
        t = self.tokens
        counts = [values.count(s) for s in statuses]
        card.set_subtitle(f"{sum(counts)} {noun} · click a bar to drill through" if values else f"No {noun} yet")
        # One set per status (zero elsewhere) so every bar gets its own status colour.
        series = QHorizontalStackedBarSeries()
        series.setBarWidth(0.6)
        for i, s in enumerate(statuses):
            bs = QBarSet(s)
            bs.append([counts[i] if j == i else 0 for j in range(len(statuses))])
            color = QColor(t[STATUS_TONE.get(s, "grey")])
            bs.setColor(color)
            bs.setBorderColor(color)
            bs.setLabelColor(QColor(t["text"]))
            bs.hovered.connect(lambda on, _i, s=s, n=counts[i]: on and _show_tip(f"{s}: {n}"))
            bs.clicked.connect(lambda _i, s=s: self.navigate.emit(page, {"status": s}))
            series.append(bs)
        series.setLabelsVisible(True)
        series.setLabelsFormat("@value")
        series.setLabelsPosition(QHorizontalStackedBarSeries.LabelsInsideEnd)
        chart = QChart()
        chart.addSeries(series)
        self._style_chart(chart)
        chart.legend().setVisible(False)
        ay = QBarCategoryAxis()
        ay.append(statuses)
        ax = self._value_axis(max(counts + [1]))
        self._style_axes(ax, ay)
        ay.setGridLineVisible(False)
        chart.addAxis(ay, Qt.AlignLeft)
        chart.addAxis(ax, Qt.AlignBottom)
        series.attachAxis(ay)
        series.attachAxis(ax)
        self._set_chart(view, chart)

    def set_tokens(self, tokens):
        super().set_tokens(tokens)
        for c in list(self.kpis.values()) + list(self.metrics.values()):
            c.apply_tokens(tokens)
        self.actions_table.set_tokens(tokens)
        self.ms_table.set_tokens(tokens)


def _days_left(svc: TrackerService, d) -> int | None:
    return (d - svc.today).days if d else None


def _days_text(v) -> str:
    if v is None or v == "":
        return "—"
    if v == 0:
        return "Today"
    return f"{v} days" if v > 0 else f"{-v} days ago"


def _action_columns(svc: TrackerService) -> list[Column]:
    return [
        Column("Type", lambda a: a.source, "pill", "EQ, CERPAC, TWP or business visa", 125),
        Column("Status", lambda a: a.status, "pill", width=190),
        Column("Position", lambda a: a.position, width=280),
        Column("Expat", lambda a: a.person, width=150),
        Column("Due date", lambda a: a.expiry, "date", "Expiry date, or expected departure date", 115, True),
        Column("Due in", lambda a: _days_left(svc, a.expiry), "int", width=105, fmt=_days_text),
        Column("Why it is flagged", lambda a: a.trigger, width=300),
        Column("Next step", lambda a: a.next_step, width=380),
    ]


def _event_columns(svc: TrackerService) -> list[Column]:
    return [
        Column("Date", lambda e: e.when, "date", "Date the milestone is reached", 115),
        Column("In (days)", lambda e: (e.when - svc.today).days, "int", width=105, fmt=_days_text),
        Column("Type", lambda e: e.source, "pill", width=125),
        Column("Milestone", lambda e: e.kind, width=240),
        Column("Position", lambda e: e.position, width=260),
        Column("Expat", lambda e: e.person, width=140),
        Column("Expiry date", lambda e: e.anchor, "date", "The expiry (or expected departure) this milestone leads to", 115),
        Column("State", lambda e: e.state(svc.today), "pill",
               "Upcoming · Due now (trigger passed, expiry ahead) · Expired · Passed", 110),
        Column("Details", lambda e: e.detail, width=420),
    ]


# --- Record pages -----------------------------------------------------------

@dataclass
class Filter:
    """One filter dropdown above a table."""
    key: str                                  # name used by navigation, e.g. {"status": "EQ Expired"}
    all_label: str                            # first entry: no filtering
    options: list | Callable[[list], list]    # [value or (label, value)], or rows -> that list (rebuilt on refresh)
    test: Callable[[object, object], bool]    # test(row, value): keep this row?
    tooltip: str = ""


MONTHS = [(date(2000, m, 1).strftime("%B"), m) for m in range(1, 13)]
EXPIRING = [("Already expired", -1), ("Expiring within 30 days", 30), ("Expiring within 60 days", 60),
            ("Expiring within 90 days", 90), ("Expiring within 6 months", 182), ("Expiring within 12 months", 365)]


def date_filters(svc: TrackerService, date_of: Callable[[object], date | None], what: str) -> list[Filter]:
    """Year, month and upcoming-expiry filters on one date of the row (e.g. the EQ expiry)."""
    def years(rows):
        dates = [date_of(r) for r in rows]
        return [(str(y), y) for y in sorted({d.year for d in dates if d})]

    def in_year(row, year):
        d = date_of(row)
        return d is not None and d.year == year

    def in_month(row, month):
        d = date_of(row)
        return d is not None and d.month == month

    def expiring(row, days):
        d = date_of(row)
        if d is None:
            return False
        left = (d - svc.today).days
        return left < 0 if days < 0 else 0 <= left <= days

    return [
        Filter("year", "All years", years, in_year, f"Show only rows whose {what} is in this year"),
        Filter("month", "All months", MONTHS, in_month,
               f"Show only rows whose {what} is in this month (combine with a year, or any year)"),
        Filter("expiring", "Any expiry date", EXPIRING, expiring, f"Upcoming {what}: expired, or due within …"),
    ]


class TablePage(Page):
    # (filter key, "All …" label, column header, [value or (label, value)]): rows whose column shows the value
    filter_specs: list[tuple[str, str, str, list]] = []
    search_hint = "Search…"
    empty_message = ""
    noun = "record"
    has_search = True

    def __init__(self, svc, tokens, columns: list[Column], filters: list | None = None):
        """filters: Filter objects and/or filter_specs tuples, in display order (default: filter_specs)."""
        super().__init__(svc, tokens)
        columns = [_client_column(svc)] + columns
        self.columns = columns
        self._selection_buttons: list[QPushButton] = []  # enabled only while rows are selected
        lay = QVBoxLayout(self)
        lay.setContentsMargins(24, 20, 24, 24)
        lay.setSpacing(12)

        # Row 1: this table's search box, and the action buttons (moved underneath on narrow windows).
        toolbar = SplitBar(breakpoint=900)
        self.search = QLineEdit()
        self.search.setObjectName("Search")
        self.search.setPlaceholderText(f"{self.search_hint}  (Ctrl+F)")
        self.search.setClearButtonEnabled(True)
        self.search.setMinimumWidth(260)
        self.search.setMaximumWidth(460)
        self.search.setAccessibleName(f"Search {self.title}")
        self._search_timer = debounced(self, 200, self._apply_search)
        self.search.textChanged.connect(lambda _: self._search_timer.start())
        toolbar.left.addWidget(self.search, 1)
        toolbar.right.addStretch()
        self._buttons(toolbar.right)
        lay.addWidget(toolbar)

        # Row 2: filters.
        bar = QHBoxLayout()
        bar.setSpacing(8)
        self.filters: dict[str, QComboBox] = {}
        self._filter_data: dict[str, list] = {}
        self._specs: dict[str, Filter] = {}
        for spec in (filters if filters is not None else self.filter_specs):
            f = spec if isinstance(spec, Filter) else self._column_filter(*spec)
            self._specs[f.key] = f
            cb = QComboBox()
            cb.setSizeAdjustPolicy(QComboBox.AdjustToContents)
            cb.setToolTip(f.tooltip)
            cb.setAccessibleName(f.tooltip or f.all_label)
            self.filters[f.key] = cb
            self._fill_filter(f, [])
            cb.currentIndexChanged.connect(lambda _i, k=f.key: self._filter_changed(k))
            bar.addWidget(cb)
        self.clear_btn = QPushButton("Clear filters")
        self.clear_btn.setObjectName("Ghost")
        self.clear_btn.setCursor(Qt.PointingHandCursor)
        self.clear_btn.clicked.connect(lambda: self.apply_filters({}))
        self.clear_btn.setVisible(False)
        self.count = QLabel()
        self.count.setObjectName("Muted")
        bar.addWidget(self.clear_btn)
        bar.addWidget(self.count)
        bar.addStretch()
        lay.addLayout(bar)

        # Shared tracker: the records are edited in Excel; this note says so and opens the workbook.
        self.shared_note = QFrame()
        self.shared_note.setObjectName("SharedNote")
        note = QHBoxLayout(self.shared_note)
        note.setContentsMargins(12, 8, 12, 8)
        self.shared_text = QLabel()
        self.shared_text.setObjectName("Muted")
        self.shared_text.setWordWrap(True)
        note.addWidget(self.shared_text, 1)
        self.shared_btn = QPushButton("Open shared tracker")
        self.shared_btn.setCursor(Qt.PointingHandCursor)
        self.shared_btn.clicked.connect(self._open_shared)
        note.addWidget(self.shared_btn)
        self.shared_note.setVisible(False)
        lay.addWidget(self.shared_note)

        card = Card(padding=0)
        self.model = RowTableModel(columns, tokens, lambda: svc.today)
        self.table = DataTable(self.model, tokens, self.title)
        self.table.activated.connect(lambda _: self.edit())
        self.table.delete_pressed.connect(self.delete)
        self.table.selectionModel().selectionChanged.connect(self._update_buttons)
        self.stack = QStackedLayout()
        self.stack.addWidget(self.table)
        self.empty = EmptyState(f"No {self.noun}s yet", self.empty_message)
        self.stack.addWidget(self.empty)
        card.body.addLayout(self.stack)
        lay.addWidget(card, 1)
        self._update_count()
        self._update_buttons()

    def _column_filter(self, key: str, all_label: str, header: str, values: list) -> Filter:
        col = self.columns[self._col(header)]

        def test(row, value):
            return self.model.display(row, col) in (value if isinstance(value, tuple) else (value,))
        return Filter(key, all_label, list(values), test, f"Show only rows with this {header}")

    def _fill_filter(self, f: Filter, rows: list) -> None:
        """(Re)build a dropdown's entries, keeping the current choice when it is still offered."""
        cb = self.filters[f.key]
        old = self._filter_data.get(f.key)
        current = old[max(cb.currentIndex(), 0)] if old else ""
        options = f.options(rows) if callable(f.options) else f.options
        data: list = [""]
        cb.blockSignals(True)
        cb.clear()
        cb.addItem(f.all_label)
        for v in options:
            label, value = v if isinstance(v, tuple) else (v, v)
            cb.addItem(label)
            data.append(value)
        self._filter_data[f.key] = data
        cb.setCurrentIndex(data.index(current) if current in data else 0)
        cb.blockSignals(False)

    def _selection_button(self, b: QPushButton) -> QPushButton:
        self._selection_buttons.append(b)
        return b

    def _update_buttons(self, *_) -> None:
        has = self.table.selectionModel().hasSelection()
        for b in self._selection_buttons:
            b.setEnabled(has)

    def _selected(self, action: str) -> list:
        """Selected rows, or an explanation when none are selected."""
        sel = self.table.selected_rows()
        if not sel:
            QMessageBox.information(self, "Nothing selected",
                                    f"Select one or more {self.noun}s first, then {action}. "
                                    "Use Ctrl+click or Shift+click to select several.")
        return sel

    def _col(self, header: str) -> int:
        return next(i for i, c in enumerate(self.columns) if c.header == header)

    def _filter_changed(self, key: str) -> None:
        cb = self.filters[key]
        value = self._filter_data[key][max(cb.currentIndex(), 0)]
        test = self._specs[key].test
        self.table.proxy.set_row_filter(key, None if value == "" else (lambda row, v=value: test(row, v)))
        for cb in self.filters.values():
            # Highlight dropdowns that are narrowing the list so active filters are obvious.
            active = cb.currentIndex() > 0
            if cb.property("active") != active:
                cb.setProperty("active", active)
                cb.style().unpolish(cb)
                cb.style().polish(cb)
        self.clear_btn.setVisible(any(cb.currentIndex() > 0 for cb in self.filters.values()))
        self._update_count()

    def apply_filters(self, filters: dict) -> None:
        for key, cb in self.filters.items():
            wanted, options = filters.get(key, ""), self._filter_data[key]
            cb.setCurrentIndex(options.index(wanted) if wanted in options else 0)

    def _buttons(self, bar: QHBoxLayout) -> None:
        delete = self._selection_button(QPushButton("Delete"))
        delete.setObjectName("Danger")
        delete.setToolTip(f"Delete the selected {self.noun}s (Delete key)")
        delete.clicked.connect(self.delete)
        edit = self._selection_button(QPushButton("Edit"))
        edit.setToolTip(f"Edit the selected {self.noun} (Enter or double-click)")
        edit.clicked.connect(self.edit)
        add = QPushButton(f"+  Add {self.noun}")
        add.setObjectName("Primary")
        add.setToolTip(f"Add a new {self.noun} (Ctrl+N)")
        add.clicked.connect(self.add)
        for b in (delete, edit, add):
            b.setCursor(Qt.PointingHandCursor)
            bar.addWidget(b)

    def rows(self) -> list: return []

    def refresh(self) -> None:
        rows = self.rows()
        self.model.set_rows(rows)
        for f in self._specs.values():
            if callable(f.options):  # e.g. the years present in the data
                self._fill_filter(f, rows)
                self._filter_changed(f.key)
        self.table.setColumnHidden(0, self.svc.client_id is not None)
        self.stack.setCurrentIndex(0 if rows else 1)
        self._update_count()
        self._update_buttons()
        self._refresh_shared_note()

    def _refresh_shared_note(self) -> None:
        from .. import shared as S
        path = S.shared_path(self.svc.db, self.svc.client_id)
        self.shared_note.setVisible(path is not None)
        if path is None:
            return
        st = S.status(self.svc.db, self.svc.client_id)
        when = _since(st.synced)
        self.shared_text.setText(
            "Shared tracker: everyone edits this client's records in Excel, and the app updates automatically. "
            "To add, change or delete a record, or set its Action status, open the shared tracker."
            + (f"  Last updated {when}." if when else "")
            + (f"  ⚠ {st.error}" if st.error else "") + (f"  ⚠ {st.held}" if st.held else ""))

    def _open_shared(self) -> None:
        from .. import shared as S
        path = S.shared_path(self.svc.db, self.svc.client_id)
        if path is not None:
            open_shared(path)

    def _update_count(self) -> None:
        if not hasattr(self, "table"):
            return
        shown, total = self.table.proxy.rowCount(), self.model.rowCount()
        self.count.setText(plural(total, self.noun) if shown == total else f"{shown} of {plural(total, self.noun)}")
        self.clear_btn.setVisible(any(cb.currentIndex() > 0 for cb in self.filters.values()))

    def set_search(self, text: str) -> None:
        """Put text in this table's search box and apply it straight away (used when opening a record)."""
        self.search.blockSignals(True)
        self.search.setText(text)
        self.search.blockSignals(False)
        self._apply_search()

    def _apply_search(self) -> None:
        self._search_timer.stop()
        self.table.proxy.set_text(self.search.text())
        self._update_count()

    def set_tokens(self, tokens):
        super().set_tokens(tokens)
        self.table.set_tokens(tokens)

    def _confirm_delete(self, rows: list, title_of, note: str = "") -> bool:
        n = len(rows)
        names = "\n".join(f"• {title_of(r)}" for r in rows[:8]) + (f"\n… and {n - 8} more" if n > 8 else "")
        return QMessageBox.warning(
            self, f"Delete {plural(n, self.noun)}?",
            f"{'This' if n == 1 else 'These'} will be deleted, with {'its' if n == 1 else 'their'} milestones "
            f"and reminders:\n\n{names}\n\n{note + chr(10) + chr(10) if note else ''}A backup is saved first, so "
            "you can undo this in Data & Settings → Import & backups → Restore previous data.",
            QMessageBox.Yes | QMessageBox.Cancel, QMessageBox.Cancel) == QMessageBox.Yes

    def _backup_before_delete(self) -> None:
        try:
            self.svc.db.backup("before-delete")
        except (OSError, sqlite3.Error):
            pass  # deleting is still allowed; Activity History keeps a record of what was removed

    def add(self): ...
    def edit(self): ...
    def delete(self): ...


FILLED = "Filled"


def _html(text: str) -> str:
    return html.escape(text or "")


def _since(iso: str) -> str:
    """'just now', '5 min ago', or the date and time."""
    try:
        t = datetime.fromisoformat(iso)
    except ValueError:
        return ""
    mins = int((datetime.now() - t).total_seconds() // 60)
    if mins < 1:
        return "just now"
    if mins < 60:
        return f"{mins} min ago"
    return f"{t:%d %b %Y, %H:%M}"


def _eq_status_test(row: EQRow, value: str) -> bool:
    if value == R.VACANT:
        return row.calc.vacant
    if value == FILLED:
        return not row.calc.vacant
    return row.calc.status == value


class EQPage(TablePage):
    title = "EQ Positions"
    subtitle = ("Expatriate Quota positions: EQ expiry = FMI approval + 2 years · EQ notice 12 months before · "
                "blackout 6 months before")
    search_hint = "Search by EQ position or expat name…"
    empty_message = ("Import your Excel tracker in Data & Settings → Import & backups, or click "
                     "“+ Add EQ position”.")
    noun = "EQ position"

    def __init__(self, svc, tokens):
        cols = [
            Column("S/N", lambda r: r.rec.sn, "int", width=60),
            Column("EQ position title", lambda r: r.rec.title, width=300),
            Column("EQ status", lambda r: r.calc.status, "pill",
                   "On Track → EQ Notify (12 mo) → Heads-up (8 mo) → EQ Blackout (6 mo) → EQ Expired", 130),
            Column("Renewal", lambda r: r.calc.lifecycle, "pill",
                   "Renewable · Final term (active, cannot be renewed once expired) · "
                   "Expired – renewable · Expired – non-renewable", 180),
            Column("Expat", lambda r: r.expat or R.VACANT, "text",
                   "Who holds the position, from the CERPAC page (Vacant if no CERPAC is linked)", 170),
            Column("CERPAC expiry", lambda r: r.cerpac_expiry, "date",
                   "CERPAC expiry of the expat holding this position (from the CERPAC page)", 120, True),
            Column("First grant", lambda r: r.rec.first_grant, "date", width=115),
            Column("FMI approval", lambda r: r.rec.fmi_approval, "date",
                   "Most recent FMI approval. Use 'Update FMI approval' to change it for selected rows", 120),
            Column("EQ expiry", lambda r: r.calc.expiry, "date", "FMI approval + 2 years", 115, True),
            Column("EQ notification", lambda r: r.calc.eq_notification, "date", "EQ expiry − 12 months", 125, True),
            Column("Blackout date", lambda r: r.calc.blackout_date, "date",
                   "EQ expiry − 6 months: EQ unavailable for new expat or CERPAC renewal", 120, True),
            Column("Blackout", lambda r: r.calc.blackout, "pill", "Closed when EQ expiry ≤ today + 6 months", 100),
            Column("Heads-up", lambda r: r.calc.lead_to_blackout, "date",
                   "EQ expiry − 8 months (2 months before blackout)", 115, True),
            Column("Lifespan end", lambda r: r.calc.validity, "date",
                   "First grant + maximum EQ lifespan (Data & Settings → Preferences)", 120),
            Column("Shelf life (mo)", lambda r: r.calc.shelf_life_months if r.calc.expiry else "", "int",
                   "Remaining whole months incl. renewal (to EQ expiry if final term, else to lifespan end)", 115,
                   fmt=lambda v: _shelf(v)),
            Column("Notes", lambda r: r.rec.notes, width=240),
        ]
        super().__init__(svc, tokens, cols, [
            Filter("status", "All EQ statuses",
                   R.EQ_STATUSES + [("Vacant", R.VACANT), ("Filled", FILLED)],
                   _eq_status_test, "Show only positions with this EQ status, or only vacant / filled positions"),
            ("renewal", "All renewal states", "Renewal", R.LIFECYCLES),
            *date_filters(svc, lambda r: r.calc.expiry, "EQ expiry"),
        ])

    def _buttons(self, bar):
        fmi = self._selection_button(QPushButton("Update FMI approval…"))
        fmi.setToolTip("Set the most recent FMI approval date for the selected positions; the EQ expiry and "
                       "notices recalculate automatically")
        fmi.setCursor(Qt.PointingHandCursor)
        fmi.clicked.connect(self.update_fmi)
        bar.addWidget(fmi)
        super()._buttons(bar)

    def rows(self) -> list[EQRow]:
        return self.svc.eq_rows

    def add(self):
        cid = self.require_client("add an EQ position")
        if cid is None or self.shared_block([cid]):
            return
        self._open(EQPosition(None, self.svc.db.next_sn("eq_positions", cid), "", None, None, client_id=cid))

    def edit(self):
        sel = self._selected("click Edit")
        if sel and not self.shared_block([_client_of(sel[0])]):
            self._open(sel[0].rec)

    def _open(self, rec: EQPosition):
        db = self.svc.db
        holder = next((r.expat for r in self.svc.eq_rows if rec.id is not None and r.rec.id == rec.id), "")
        dlg = EQDialog(rec, self.svc.today, self.svc.lifespan_years, self,
                       sn_owner=lambda sn: db.sn_taken("eq_positions", sn, rec.client_id, rec.id), holder=holder)
        if dlg.exec():
            saved = dlg.result_record()
            db.save_eq(saved)
            self.data_changed.emit()
            self.message.emit(f"{'Saved' if rec.id else 'Added'} EQ position {saved.title}.")

    def update_fmi(self):
        sel = self._selected("click Update FMI approval")
        if not sel or self.shared_block(_client_of(r) for r in sel):
            return
        dlg = FmiUpdateDialog([r.rec for r in sel], self.svc.today, self.svc.lifespan_years, self)
        if dlg.exec():
            self.svc.db.set_fmi_approval([r.rec.id for r in sel], dlg.value())
            self.data_changed.emit()
            self.message.emit(f"FMI approval updated on {plural(len(sel), 'EQ position')}.")

    def delete(self):
        sel = self._selected("click Delete")
        if sel and not self.shared_block(_client_of(r) for r in sel) and self._confirm_delete(sel, lambda r: f"{r.rec.title} ({r.expat or R.VACANT})",
                                        "CERPACs on these positions are kept and show “No EQ position”."):
            self._backup_before_delete()
            self.svc.db.delete_eq([r.rec.id for r in sel])
            self.data_changed.emit()
            self.message.emit(f"Deleted {plural(len(sel), 'EQ position')}.")


class CerpacPage(TablePage):
    title = "CERPAC"
    subtitle = ("One CERPAC per expat, linked to the EQ position they hold · notices 4 months and 1 month before "
                "CERPAC expiry")
    search_hint = "Search by expat name or EQ position…"
    empty_message = ("Import your Excel tracker in Data & Settings → Import & backups (each expat on the EQ & CERPAC "
                     "sheet becomes a CERPAC), or click “+ Add CERPAC”.")
    noun = "CERPAC"

    def __init__(self, svc, tokens):
        cols = [
            Column("S/N", lambda r: r.rec.sn, "int", width=60),
            Column("Expat", lambda r: r.rec.expat or "(name not set)", width=220),
            Column("EQ position", lambda r: r.position, "text", "The EQ position this expat holds", 290),
            Column("CERPAC expiry", lambda r: r.rec.cerpac_expiry, "date", width=120, red_if_past=True),
            Column("Expires in", lambda r: _days_left(svc, r.rec.cerpac_expiry), "int", width=105, fmt=_days_text),
            Column("CERPAC status", lambda r: r.calc.status, "pill",
                   "Valid → 4-month notice → 1-month notice → CERPAC Expired", 140),
            Column("CERPAC notice 1", lambda r: r.calc.notification, "date", "CERPAC expiry − 4 months", 130, True),
            Column("CERPAC notice 2", lambda r: r.calc.final_notification, "date", "CERPAC expiry − 1 month",
                   130, True),
            Column("EQ status", lambda r: r.eq_status, "pill",
                   "Status of the linked EQ position: no CERPAC renewal on an EQ in blackout or expired", 130),
            Column("EQ expiry", lambda r: r.eq.calc.expiry if r.eq else None, "date",
                   "Expiry of the linked EQ position", 115, True),
            Column("EQ blackout", lambda r: r.eq.calc.blackout_date if r.eq else None, "date",
                   "From this date the EQ is unavailable for CERPAC renewal", 120, True),
            Column("Notes", lambda r: r.rec.notes, width=240),
        ]
        super().__init__(svc, tokens, cols, [
            ("status", "All CERPAC statuses", "CERPAC status", R.CERPAC_STATUSES),
            ("eq_status", "All EQ statuses", "EQ status", R.EQ_STATUSES + [R.NO_EQ_POSITION]),
            *date_filters(svc, lambda r: r.rec.cerpac_expiry, "CERPAC expiry"),
        ])

    def rows(self) -> list[CerpacRow]:
        return self.svc.cerpac_rows

    def add(self):
        cid = self.require_client("add a CERPAC")
        if cid is None or self.shared_block([cid]):
            return
        self._open(Cerpac(None, self.svc.db.next_sn("cerpacs", cid), "", client_id=cid))

    def edit(self):
        sel = self._selected("click Edit")
        if sel and not self.shared_block([_client_of(sel[0])]):
            self._open(sel[0].rec)

    def _open(self, rec: Cerpac):
        db = self.svc.db
        positions = []
        for r in self.svc.eq_rows:
            if r.rec.client_id != rec.client_id:
                continue
            others = [c.rec.expat for c in self.svc.cerpac_rows if c.rec.eq_id == r.rec.id and c.rec.id != rec.id]
            positions.append((r.rec.id, f"#{r.rec.sn or '-'}  {r.rec.title}", r.calc, " / ".join(others)))
        dlg = CerpacDialog(rec, self.svc.today, positions, self,
                           sn_owner=lambda sn: db.sn_taken("cerpacs", sn, rec.client_id, rec.id))
        if dlg.exec():
            saved = dlg.result_record()
            db.save_cerpac(saved)
            self.data_changed.emit()
            self.message.emit(f"{'Saved' if rec.id else 'Added'} CERPAC for {saved.expat}.")

    def delete(self):
        sel = self._selected("click Delete")
        if sel and not self.shared_block(_client_of(r) for r in sel) and self._confirm_delete(sel, lambda r: f"{r.rec.expat or '(name not set)'} ({r.position})",
                                        "Their EQ positions are kept and become vacant."):
            self._backup_before_delete()
            self.svc.db.delete_cerpac([r.rec.id for r in sel])
            self.data_changed.emit()
            self.message.emit(f"Deleted {plural(len(sel), 'CERPAC')}.")


def _permit_status_test(row: PermitRow, value) -> bool:
    if value == R.PT_CONFLICT:
        return row.calc.conflict
    if value == R.PERMIT_GOOD and row.calc.conflict:  # not on track until the dates are confirmed
        return False
    return row.calc.status in (value if isinstance(value, tuple) else (value,))


class PermitPage(TablePage):
    """Register of one document type with a maximum stay (Temporary Work Permits or business visas)."""
    ptype: R.PermitType
    search_hint = "Search by expat name…"

    def __init__(self, svc, tokens):
        t = self.ptype
        cols = [
            Column("S/N", lambda r: r.rec.sn, "int", width=60),
            Column("Name of expat", lambda r: r.rec.expat, width=230),
            Column("Status", lambda r: r.calc.status, "pill",
                   "Awaiting arrival → In country → Departure due → Overstay / Departed; without an arrival: "
                   "Expiring unused → Expired unused", 150),
            Column(t.approval_label, lambda r: r.rec.approval_date, "date", width=120),
            Column("Expiry date", lambda r: r.rec.expiry, "date", width=120, red_if_past=True),
            Column("Arrival date", lambda r: r.rec.arrival, "date", "A future date is a planned arrival", 120),
            Column("Expected departure", lambda r: r.calc.departure, "date",
                   f"Arrival date + {t.stay_days} days (maximum stay)", 150, True),
            Column("Due in", lambda r: _days_left(svc, r.calc.due), "int",
                   "Days to the expected departure, or to the expiry while no arrival is recorded", 105, fmt=_days_text),
            Column("Notice date", lambda r: r.calc.notice, "date",
                   f"{t.notice_days} days before the expected departure (or the expiry while unused)", 120, True),
            Column("Date check", lambda r: R.PT_CONFLICT if r.calc.conflict else "OK" if r.calc.due else "", "pill",
                   "Whether the document is still valid on the expected departure date", 200),
            Column("Actual departure", lambda r: r.rec.departed, "date", "Recorded in the app; stops the reminders", 135),
            Column("Notes", lambda r: r.rec.notes, width=240),
        ]
        super().__init__(svc, tokens, cols, [
            Filter("status", "All statuses",
                   R.PERMIT_STATUSES + [R.PT_CONFLICT, ("Present in the country", R.PERMIT_PRESENT),
                                        ("On track (in country / awaiting)", R.PERMIT_GOOD),
                                        ("Expired or overstay", R.PERMIT_BAD)],
                   _permit_status_test, "Show only records with this status"),
            *date_filters(svc, lambda r: r.rec.expiry, "expiry date"),
            Filter("departing", "Any departure date",
                   [("Departure overdue", -1), ("Departing within 7 days", 7), ("Departing within 14 days", 14),
                    ("Departing within 30 days", 30), ("Departing within 60 days", 60)],
                   self._departing, "Expected departure: overdue, or within … (departed expats are left out)"),
        ])

    def _departing(self, row: PermitRow, days: int) -> bool:
        if row.calc.departure is None or row.calc.status == R.PT_DEPARTED:
            return False
        left = (row.calc.departure - self.svc.today).days
        return left < 0 if days < 0 else 0 <= left <= days

    def _buttons(self, bar):
        left = self._selection_button(QPushButton("Record departure…"))
        left.setToolTip("Record the date the selected expats left the country; their reminders stop")
        left.setCursor(Qt.PointingHandCursor)
        left.clicked.connect(self.record_departure)
        bar.addWidget(left)
        super()._buttons(bar)

    def rows(self) -> list[PermitRow]:
        return self.svc.permit_rows[self.ptype.source]

    def add(self):
        cid = self.require_client(f"add a {self.ptype.name}")
        if cid is not None and not self.shared_block([cid]):
            self._open(Permit(None, self.svc.db.next_sn(self.ptype.table, cid), "", client_id=cid))

    def edit(self):
        sel = self._selected("click Edit")
        if sel and not self.shared_block([_client_of(sel[0])]):
            self._open(sel[0].rec)

    def _open(self, rec: Permit):
        db = self.svc.db
        dlg = PermitDialog(self.ptype, rec, self.svc.today, self,
                           sn_owner=lambda sn: db.sn_taken(self.ptype.table, sn, rec.client_id, rec.id))
        if dlg.exec():
            saved = dlg.result_record()
            db.save_permit(self.ptype.source, saved)
            self.data_changed.emit()
            self.message.emit(f"{'Saved' if rec.id else 'Added'} {self.ptype.name} for {saved.expat}.")

    def record_departure(self):
        sel = self._selected("click Record departure")
        if not sel or self.shared_block(_client_of(r) for r in sel):
            return
        dlg = DepartureDialog([r.rec for r in sel], self.svc.today, self)
        if dlg.exec():
            self.svc.db.set_departed(self.ptype.source, [r.rec.id for r in sel], dlg.value())
            self.data_changed.emit()
            self.message.emit(f"Departure recorded for {plural(len(sel), 'expat')}.")

    def delete(self):
        sel = self._selected("click Delete")
        if sel and not self.shared_block(_client_of(r) for r in sel) and self._confirm_delete(sel, lambda r: r.rec.expat):
            self._backup_before_delete()
            self.svc.db.delete_permits(self.ptype.source, [r.rec.id for r in sel])
            self.data_changed.emit()
            self.message.emit(f"Deleted {plural(len(sel), self.noun)}.")


class TWPPage(PermitPage):
    ptype = R.TWP
    title = "Temporary Work Permits (TWP)"
    subtitle = (f"Expected departure = arrival + {R.TWP.stay_days} days · notice {R.TWP.notice_days} days before · "
                "record the actual departure to close a stay")
    empty_message = ("Import a workbook with a TWP sheet in Data & Settings → Import & backups, or click "
                     "“+ Add TWP”.")
    noun = "TWP"


class BusinessVisaPage(PermitPage):
    ptype = R.BUSINESS_VISA
    title = "Business Visas"
    subtitle = (f"Expected departure = arrival + {R.BUSINESS_VISA.stay_days} days · notice "
                f"{R.BUSINESS_VISA.notice_days} days before · record the actual departure to close a stay")
    empty_message = ("Import a workbook with a Business Visa sheet in Data & Settings → Import & backups, or click "
                     "“+ Add business visa”.")
    noun = "business visa"


class AlertsPage(TablePage):
    title = "Milestones"
    subtitle = ("Every EQ, CERPAC, TWP and business visa milestone with its date and what to do · mark items in progress or done to "
                "stop reminders")
    open_record = Signal(str, object)  # page key, filters: double-click jumps to the record
    filter_specs = [
        ("state", "All states", "State",
         [("Due now + upcoming", (R.STATE_DUE, R.STATE_UPCOMING))] + R.EVENT_STATES),
        ("type", "All types", "Type", list(R.SOURCES)),
        ("milestone", "All milestones", "Milestone",
         [R.EV_EQ_NOTIFY, R.EV_HEADS_UP, R.EV_BLACKOUT, R.EV_EXPIRY, R.EV_CERPAC_NOTIFY, R.EV_CERPAC_FINAL_NOTIFY,
          R.EV_CERPAC_EXPIRY, *R.PERMIT_KINDS]),
        ("action", "All actions", "Action", list(ACTION_STATUSES)),
    ]
    empty_message = "Milestones appear here once you add EQ positions, CERPACs, TWPs or business visas."
    search_hint = "Search by EQ position, expat or milestone…"
    noun = "milestone"

    def __init__(self, svc, tokens):
        statuses: dict[str, str] = {}
        columns = _event_columns(svc)
        columns.insert(2, Column(
            "Action", lambda e: statuses.get(matter_key(e), STATUS_NOT_STARTED), "pill",
            "Not started · In progress (stops escalation) · Done (stops all emails). Applies to every milestone "
            "of the same expiry.", 110))
        super().__init__(svc, tokens, columns)
        self._statuses = statuses
        self.apply_filters({"state": (R.STATE_DUE, R.STATE_UPCOMING)})

    def apply_filters(self, filters: dict) -> None:
        super().apply_filters(filters or {"state": (R.STATE_DUE, R.STATE_UPCOMING)})

    def _buttons(self, bar):
        for text, status, name, tip in (
                ("Reset", STATUS_NOT_STARTED, "Ghost", "Set the selected items back to Not started"),
                ("Mark in progress", STATUS_IN_PROGRESS, "", "Work has started: stops escalation emails"),
                ("Mark done", STATUS_DONE, "Primary", "Finished: stops every email for these items")):
            b = self._selection_button(QPushButton(text))
            if name:
                b.setObjectName(name)
            b.setToolTip(tip)
            b.setCursor(Qt.PointingHandCursor)
            b.clicked.connect(lambda _=False, s=status: self._set_status(s))
            bar.addWidget(b)

    def edit(self):
        """Enter / double-click: open the record this milestone belongs to."""
        sel = self.table.selected_rows()
        if sel:
            e = sel[0]
            self.open_record.emit(R.PAGE_OF[e.source],
                                  {"search": e.position if e.source == R.SRC_EQ else e.person})

    def delete(self):  # milestones are calculated, not stored
        pass

    def _set_status(self, status: str) -> None:
        sel = self._selected("choose an action")
        if not sel or self.shared_block(e.client_id for e in sel):
            return
        done = set()
        for e in sel:
            m = matter_key(e)
            if m not in done:
                done.add(m)
                expiry = (e.anchor or e.when).strftime("%d-%b-%Y")
                self.svc.db.set_matter_status(m, status, f"{e.source} {e.position} / {e.person} (expires {expiry})")
        self.refresh()
        self.message.emit(f"{plural(len(done), 'item')} marked “{status}”.")

    def rows(self):
        return self.svc.events

    def refresh(self):
        self._statuses.clear()
        self._statuses.update(self.svc.db.matter_statuses())
        super().refresh()
        self.table.sortByColumn(0, Qt.AscendingOrder)


# --- Data & settings --------------------------------------------------------

class DataPage(Page):
    title = "Data & Settings"
    subtitle = "Clients and teams · email notifications · import, export and backups · reminder rules · preferences"
    theme_changed = Signal(str)
    client_chosen = Signal(object)  # client id: the whole app switches to it

    def __init__(self, svc, tokens):
        super().__init__(svc, tokens)
        self.svc = svc
        self.tokens = tokens

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        inner = QWidget()
        inner.setObjectName("Content")
        scroll.setWidget(inner)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.addWidget(scroll)
        lay = QVBoxLayout(inner)
        lay.setContentsMargins(24, 20, 24, 24)
        lay.setSpacing(16)

        self.tabs = QTabWidget()
        self.tabs.setDocumentMode(True)
        self.tabs.addTab(self._create_clients_tab(svc), "Clients")
        # Email notification settings (was a sidebar page); refreshed when its tab is opened.
        from .notifications_page import NotificationsPage  # imported here: it imports this module
        self.notifications = NotificationsPage(svc, tokens, embedded=True)
        self.notifications.data_changed.connect(self.data_changed)
        self.notifications.message.connect(self.message)
        self.notifications.open_clients.connect(lambda: self.apply_filters({"tab": "Clients"}))
        self.tabs.addTab(self.notifications, "Notifications")
        self.tabs.addTab(self._create_backups_tab(svc), "Import && backups")  # "&&" shows a literal "&"
        self.tabs.addTab(self._create_reminder_rules_tab(svc), "Reminder rules")
        self.tabs.addTab(self._create_preferences_tab(svc), "Preferences")
        self.tabs.addTab(self._create_rules_tab(svc), "Business rules")
        lay.addWidget(self.tabs)
        lay.addStretch()
        self.tabs.currentChanged.connect(lambda _: self._refresh_notifications())

    def _refresh_notifications(self, force: bool = False) -> None:
        """The Notifications tab reads reminders and the Windows task: only refreshed while it is open."""
        if force or self.tabs.currentWidget() is self.notifications:
            self.notifications.refresh()

    def set_tokens(self, tokens):
        super().set_tokens(tokens)
        self.notifications.set_tokens(tokens)

    def apply_filters(self, filters: dict) -> None:
        """Navigation target: {"tab": "<tab title>"} opens that tab."""
        wanted = filters.get("tab")
        for i in range(self.tabs.count()):
            if self.tabs.tabText(i).replace("&&", "&") == wanted:
                self.tabs.setCurrentIndex(i)

    def _create_clients_tab(self, svc) -> QWidget:
        """Clients tab: pick a client (dropdown when there are several), then manage its team."""
        from ..client_manager import ClientManager

        tab = QWidget()
        lay = QVBoxLayout(tab)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(16)
        self.client_mgr = ClientManager(svc.db)
        self._client_id: int | None = None

        card = Card()
        head = QHBoxLayout()
        head.setSpacing(10)
        head.addWidget(_title("Client"))
        self.client_picker = QComboBox()
        self.client_picker.setMinimumWidth(340)
        self.client_picker.setPlaceholderText("Select a client…")
        self.client_picker.setToolTip("Choose the client whose team you want to see and manage")
        self.client_picker.currentIndexChanged.connect(self._client_selected)
        self.client_single = QLabel()
        self.client_single.setObjectName("ClientName")
        head.addWidget(self.client_picker)
        head.addWidget(self.client_single)
        head.addStretch()
        new_btn = QPushButton("+  New client")
        new_btn.setObjectName("Primary")
        new_btn.clicked.connect(self._add_client)
        self.edit_client_btn = QPushButton("Edit client")
        self.edit_client_btn.clicked.connect(self._edit_client)
        self.archive_client_btn = QPushButton("Archive client")
        self.archive_client_btn.setObjectName("Danger")
        self.archive_client_btn.setToolTip("Hide this client, its records and its reminders. You can restore it "
                                           "later with “Archived clients…”.")
        self.archive_client_btn.clicked.connect(self._archive_client)
        self.archived_btn = QPushButton("Archived clients…")
        self.archived_btn.setObjectName("Ghost")
        self.archived_btn.setToolTip("Restore a client you archived earlier")
        self.archived_btn.clicked.connect(self._restore_client)
        for b in (self.archived_btn, self.edit_client_btn, self.archive_client_btn, new_btn):
            b.setCursor(Qt.PointingHandCursor)
            head.addWidget(b)
        card.body.addLayout(head)
        self.client_summary = _muted("")
        self.client_warning = QLabel()
        self.client_warning.setObjectName("Warning")
        self.client_warning.setWordWrap(True)
        card.body.addWidget(self.client_summary)
        card.body.addWidget(self.client_warning)
        self.clients_empty = EmptyState("No clients yet",
                                        "Click “+ New client” to add your first client, then add its team members.")
        card.body.addWidget(self.clients_empty)
        lay.addWidget(card)

        self.team_card = Card()
        head = QHBoxLayout()
        head.setSpacing(8)
        self.team_title = _title("Team members")
        head.addWidget(self.team_title)
        head.addStretch()
        self.edit_member_btn = QPushButton("Edit")
        self.edit_member_btn.clicked.connect(self._edit_client_user)
        self.remove_member_btn = QPushButton("Remove")
        self.remove_member_btn.setObjectName("Danger")
        self.remove_member_btn.clicked.connect(self._remove_client_user)
        add_member = QPushButton("+  Add team member")
        add_member.setObjectName("Primary")
        add_member.clicked.connect(self._add_client_user)
        for b in (self.edit_member_btn, self.remove_member_btn, add_member):
            b.setCursor(Qt.PointingHandCursor)
            head.addWidget(b)
        self.team_card.body.addLayout(head)
        self.team_card.body.addWidget(_muted(
            "The same reminder rules apply to every client: the Owner gets each notice first. If an item is still "
            "not started, it is escalated to Managers and then Partners. Double-click a member to edit."))
        self.users_model = RowTableModel([
            Column("Name", lambda u: u.name or "—", width=200),
            Column("Email", lambda u: u.email, width=260),
            Column("Role", lambda u: u.role, "pill", width=110),
            Column("Receives", lambda u: ROLE_HELP.get(u.role, ""), width=330),
            Column("Status", lambda u: "Active" if u.active else "Paused", "pill", width=100),
        ], self.tokens, lambda: svc.today)
        self.users_table = DataTable(self.users_model, self.tokens, "Team members")
        self.users_table.setMinimumHeight(260)
        self.users_table.activated.connect(lambda _: self._edit_client_user())
        self.users_table.delete_pressed.connect(self._remove_client_user)
        self.users_empty = EmptyState("No team members yet",
                                      "Click “+ Add team member”. Start with the Owner — they receive every "
                                      "reminder for this client.")
        self.team_card.body.addWidget(self.users_table)
        self.team_card.body.addWidget(self.users_empty)
        lay.addWidget(self.team_card)
        lay.addStretch()
        self._reload_clients()
        return tab

    def _reload_clients(self, select_id: int | None = None) -> None:
        """Refill the client dropdown (keeping or moving the selection) and the team list."""
        clients = self.client_mgr.get_clients()
        keep = select_id if select_id is not None else self._client_id
        self.client_picker.blockSignals(True)
        self.client_picker.clear()
        for c in clients:
            n = len(self.client_mgr.db.client_users(c.id, active_only=False))
            label = c.name + (f"  ·  {c.industry}" if c.industry else "")
            self.client_picker.addItem(f"{label}  ·  {n} member{'s' if n != 1 else ''}", c.id)
        idx = self.client_picker.findData(keep)
        self.client_picker.setCurrentIndex(idx if idx >= 0 else (0 if clients else -1))
        self.client_picker.blockSignals(False)

        has = bool(clients)
        self.archived_btn.setVisible(bool(self.client_mgr.db.archived_clients()))
        self.client_picker.setVisible(len(clients) > 1)
        self.client_single.setVisible(len(clients) == 1)
        if len(clients) == 1:
            c = clients[0]
            self.client_single.setText(c.name + (f"  ·  {c.industry}" if c.industry else ""))
        self.edit_client_btn.setEnabled(has)
        self.archive_client_btn.setEnabled(has)
        self.clients_empty.setVisible(not has)
        self.client_summary.setVisible(has)
        self.team_card.setVisible(has)
        self._client_id = self.client_picker.currentData() if has else None
        self._refresh_users_table()

    def _client_selected(self) -> None:
        self._client_id = self.client_picker.currentData()
        self._refresh_users_table()
        self.client_chosen.emit(self._client_id)

    def _current_client(self):
        return self.client_mgr.db.get_client(self._client_id) if self._client_id is not None else None

    def _refresh_users_table(self) -> None:
        client = self._current_client()
        users = self.client_mgr.db.client_users(client.id, active_only=False) if client else []
        self.users_model.set_rows(users)
        self.users_table.setVisible(bool(users))
        self.users_empty.setVisible(not users)
        self.edit_member_btn.setEnabled(bool(users))
        self.remove_member_btn.setEnabled(bool(users))
        if not client:
            self.client_warning.setVisible(False)
            return
        self.team_title.setText(f"Team members · {client.name}")
        active = [u for u in users if u.active]
        counts = {r: sum(1 for u in active if u.role == r) for r in ROLES}
        self.client_summary.setText("Active team: " + " · ".join(
            f"{n} {r}{'s' if n != 1 else ''}" for r, n in counts.items()))
        self.client_warning.setText("" if counts["Owner"] else
                                    "No active Owner yet — reminders for this client have no first recipient. "
                                    "Add an Owner in Team members below.")
        self.client_warning.setVisible(not counts["Owner"])

    def _client_dialog(self, client) -> ClientDialog:
        db = self.client_mgr.db
        everyone = db.clients(active_only=False)
        archived = [c.name for c in everyone if c.status == "archived"]
        return ClientDialog(client, [c.name for c in everyone if c.status != "archived"],
                            [c.industry for c in everyone if c.industry], self, archived_names=archived)

    def _add_client(self) -> None:
        dlg = self._client_dialog(None)
        if not dlg.exec():
            return
        name, industry = dlg.values()
        try:
            new_id = self.client_mgr.add_client(name, industry)
        except sqlite3.IntegrityError:
            QMessageBox.warning(self, "Client already exists", f"A client called '{name}' already exists.")
            return
        except sqlite3.Error as e:
            QMessageBox.critical(self, "Could not add the client", f"The client was not saved.\n\nDetails: {e}")
            return
        self._reload_clients(select_id=new_id)
        self.client_chosen.emit(new_id)
        self.message.emit(f"Client '{name}' added.")
        if QMessageBox.question(self, "Add the Owner?",
                                f"'{name}' was added. Add its Owner (the person who receives every reminder) "
                                "now?") == QMessageBox.StandardButton.Yes:
            self._add_client_user()

    def _edit_client(self) -> None:
        client = self._current_client()
        if not client:
            return
        dlg = self._client_dialog(client)
        if not dlg.exec():
            return
        name, industry = dlg.values()
        try:
            self.client_mgr.db.update_client(client.id, name, industry)
        except sqlite3.IntegrityError:
            QMessageBox.warning(self, "Client already exists", f"A client called '{name}' already exists.")
            return
        except sqlite3.Error as e:
            QMessageBox.critical(self, "Could not update the client", f"Nothing was changed.\n\nDetails: {e}")
            return
        self._reload_clients()
        self.client_chosen.emit(client.id)
        self.message.emit(f"Client '{name}' saved.")

    def _archive_client(self) -> None:
        client = self._current_client()
        if not client:
            return
        db = self.client_mgr.db
        n = (len(db.eq_positions(client.id)) + len(db.cerpacs(client.id))
             + sum(len(db.permits(s, client.id)) for s in R.PERMITS))
        if QMessageBox.question(
                self, "Archive client?",
                f"Archive '{client.name}'?\n\nThe client, its {plural(n, 'record')} and its team are hidden "
                "everywhere and no reminders are sent for it. Nothing is deleted: you can bring it back at any time "
                "with “Archived clients…”.") != QMessageBox.StandardButton.Yes:
            return
        db.archive_client(client.id)
        self._client_id = None
        self._reload_clients()
        self.client_chosen.emit(self._client_id)
        self.message.emit(f"Client '{client.name}' archived.")

    def _restore_client(self) -> None:
        archived = self.client_mgr.db.archived_clients()
        if not archived:
            QMessageBox.information(self, "No archived clients", "There are no archived clients.")
            return
        labels = [c.name + (f"  ·  archived {c.archived_at[:10]}" if c.archived_at else "") for c in archived]
        choice, ok = QInputDialog.getItem(self, "Archived clients", "Restore this client:", labels, 0, False)
        if not ok:
            return
        client = archived[labels.index(choice)]
        self.client_mgr.db.unarchive_client(client.id)
        self._reload_clients(select_id=client.id)
        self.client_chosen.emit(client.id)
        self.message.emit(f"Client '{client.name}' restored.")

    def _add_client_user(self) -> None:
        clients = self.client_mgr.get_clients()
        if not clients:
            QMessageBox.information(self, "Add a client first",
                                    "Team members belong to a client. Click “+ New client” first.")
            return
        db = self.client_mgr.db
        current = self._client_id
        has_owner = current is not None and any(u.role == "Owner" and u.active for u in db.client_users(current))
        dlg = TeamMemberDialog(clients, current, None,
                               lambda cid: {u.email for u in db.client_users(cid, active_only=False)},
                               "Manager" if has_owner else "Owner", self)
        if not dlg.exec():
            return
        email, name, role, _ = dlg.values()
        try:
            self.client_mgr.add_client_user(dlg.client_id, email, name, role)
        except ValueError as e:
            QMessageBox.warning(self, "Could not add the team member", str(e))
            return
        except sqlite3.Error as e:
            QMessageBox.critical(self, "Could not add the team member", f"Nothing was saved.\n\nDetails: {e}")
            return
        self._reload_clients(select_id=dlg.client_id)
        self.client_chosen.emit(dlg.client_id)
        self.message.emit(f"{name or email} added as {role}.")

    def _selected_member(self, action: str):
        rows = self.users_table.selected_rows()
        if not rows:
            QMessageBox.information(self, "Select a team member", f"Click a team member in the list to {action} "
                                                                   "them.")
            return None
        return rows[0]

    def _edit_client_user(self) -> None:
        member = self._selected_member("edit")
        if not member:
            return
        dlg = TeamMemberDialog(self.client_mgr.get_clients(), member.client_id, member, parent=self)
        if not dlg.exec():
            return
        _, name, role, active = dlg.values()
        try:
            self.client_mgr.update_client_user(member.id, role, name, active)
        except (sqlite3.Error, ValueError) as e:
            QMessageBox.critical(self, "Could not save the team member", f"Nothing was changed.\n\nDetails: {e}")
            return
        self._refresh_users_table()
        self.data_changed.emit()
        self.message.emit(f"{name or member.email} saved.")

    def _remove_client_user(self) -> None:
        member = self._selected_member("remove")
        if not member:
            return
        who = member.name or member.email
        extra = ""
        if member.role == "Owner" and member.active and not any(
                u.role == "Owner" and u.active and u.id != member.id
                for u in self.client_mgr.db.client_users(member.client_id)):
            extra = ("\n\nThey are the only active Owner: reminders for this client will not be sent until "
                     "another Owner is added. To stop their emails for a while instead, edit them and untick "
                     "“Active”.")
        if QMessageBox.question(self, "Remove team member?",
                                f"Remove {who} ({member.role}) from this client?{extra}"
                                ) != QMessageBox.StandardButton.Yes:
            return
        self.client_mgr.db.delete_client_user(member.id)
        self._reload_clients()
        self.data_changed.emit()
        self.message.emit(f"{who} removed.")

    # kind -> (type, when it is sent); countdown kinds get "N, N and N days before …" from the settings.
    _RULE_TIMING = {
        R.EV_EQ_NOTIFY: (R.SRC_EQ, "Once, 12 months before EQ expiry"),
        R.EV_CERPAC_NOTIFY: (R.SRC_CERPAC, "Once, 4 months before CERPAC expiry"),
        R.EV_CERPAC_FINAL_NOTIFY: (R.SRC_CERPAC, "Once, 1 month before CERPAC expiry"),
        R.EV_EXPIRY: (R.SRC_EQ, "the EQ expiry date"),
        R.EV_CERPAC_EXPIRY: (R.SRC_CERPAC, "the CERPAC expiry date"),
        R.EV_BLACKOUT: (R.SRC_EQ, "the blackout start (6 months before EQ expiry)"),
        R.EV_HEADS_UP: (R.SRC_EQ, "the heads-up date (8 months before EQ expiry)"),
    }
    for _p in R.PERMIT_TYPES:
        _RULE_TIMING.update({
            _p.ev_departure_notify: (_p.source, f"Once, {_p.notice_days} days before expected departure"),
            _p.ev_departure: (_p.source, f"the expected departure (arrival + {_p.stay_days} days)"),
            _p.ev_expiry_notify: (_p.source, f"Once, {_p.notice_days} days before expiry, while unused"),
            _p.ev_expiry: (_p.source, "the expiry date, while unused"),
        })

    def _create_reminder_rules_tab(self, svc) -> QWidget:
        """Read-only summary of every reminder and escalation as currently configured on the Notifications page."""
        tab = QWidget()
        lay = QVBoxLayout(tab)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(16)

        card = Card()
        head = QHBoxLayout()
        head.addWidget(_title("Reminder rules"))
        head.addStretch()
        edit = QPushButton("Change in Notifications…")
        edit.setCursor(Qt.PointingHandCursor)
        edit.clicked.connect(lambda: self.apply_filters({"tab": "Notifications"}))
        head.addWidget(edit)
        card.body.addLayout(head)
        self.rules_summary = _muted("")
        card.body.addWidget(self.rules_summary)
        self.rules_model = RowTableModel([
            Column("Type", lambda r: r[0], "pill", width=125),
            Column("Email", lambda r: r[1], width=250),
            Column("When it is sent", lambda r: r[2], width=330),
            Column("Sent to", lambda r: r[3], width=130),
            Column("Copied to", lambda r: r[4], width=170),
            Column("Status", lambda r: r[5], "pill", width=90),
        ], self.tokens, lambda: svc.today)
        self.rules_table = DataTable(self.rules_model, self.tokens, "Reminder rules")
        self.rules_table.setSortingEnabled(False)
        self.rules_table.proxy.sort(-1)  # keep the rules in their logical order
        self.rules_table.setMinimumHeight(880)
        card.body.addWidget(self.rules_table)
        card.body.addWidget(_muted(
            "Every client uses the same rules; each client's emails go to that client's own team. Marking an item "
            "'In progress' on the Milestones page stops its escalation; 'Done' stops every email for it."))
        lay.addWidget(card)
        lay.addStretch()
        return tab

    def _refresh_reminder_rules(self) -> None:
        db = self.svc.db
        on = db.get_setting("notify_enabled") == "1"
        kinds = {k.strip() for k in db.get_setting("notify_kinds").split(",") if k.strip()}
        days = sorted(N.parse_thresholds(db.get_setting("notify_thresholds")), reverse=True)
        countdown = (", ".join(map(str, days[:-1])) + f" and {days[-1]}" if len(days) > 1 else str(days[0]))
        rows = []
        for kind in N.ALERT_KINDS:
            src, when = self._RULE_TIMING[kind]
            if kind not in R.NOTICE_KINDS:
                when = f"{countdown} days before {when}"
            rows.append((src, kind, when, "Owners", "—", "On" if on and kind in kinds else "Off"))
        esc_on = on and db.get_setting("escalate_enabled") == "1"
        steps = N.escalation_days(db)
        for stage, (label, to, cc) in {1: ("Second reminder", "Owners", "—"),
                                       2: ("Escalation to Manager", "Managers", "Owners"),
                                       3: ("Escalation to Partner", "Partners", "Owners, Managers")}.items():
            d = steps[stage]
            rows.append(("All", label, f"{d} days after the first email, if still Not started" if d else
                         "Switched off", to, cc, "On" if esc_on and d else "Off"))
        self.rules_model.set_rows(rows)
        self.rules_summary.setText(
            "Automatic emails are ON." if on else
            "Automatic emails are OFF, so nothing below is sent until you turn them on in Notifications.")

    def _create_backups_tab(self, svc) -> QWidget:
        """Create Backups & Import/Export tab."""
        tab = QWidget()
        lay = QVBoxLayout(tab)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(16)
        row = QHBoxLayout()
        row.setSpacing(16)

        imp = Card()
        imp.body.addWidget(_title("Import Excel tracker"))
        imp.body.addWidget(_muted(
            "Loads the 'EQ & CERPAC Tracker', 'TWP' and 'Business Visa' sheets from a workbook into the client "
            "selected in the sidebar. If that client already has data, you see what will change first, then choose to update "
            "and add, or to replace. A backup is saved first, so you can always go back."))
        btns = QHBoxLayout()
        btns.setSpacing(8)
        b = QPushButton("Choose workbook…")
        b.setObjectName("Primary")
        b.setCursor(Qt.PointingHandCursor)
        b.clicked.connect(self.import_excel)
        btns.addWidget(b)
        btns.addStretch()
        imp.body.addLayout(btns)
        imp.body.addStretch()

        exp = Card()
        exp.body.addWidget(_title("Export to Excel"))
        exp.body.addWidget(_muted(
            "Writes the selected client's records to the EQ & CERPAC, CERPAC, TWP and Business Visa sheets in the original column layout, with live Excel "
            "formulas so the file keeps recalculating in Excel."))
        b2 = QPushButton("Export workbook…")
        b2.setCursor(Qt.PointingHandCursor)
        b2.clicked.connect(self.export_excel)
        exp.body.addWidget(b2, 0, Qt.AlignLeft)
        exp.body.addStretch()
        row.addWidget(imp, 1)
        row.addWidget(exp, 1)
        lay.addLayout(row)
        lay.addWidget(self._create_shared_card())

        bak = Card()
        bak.body.addWidget(_title("Backups"))
        bak.body.addWidget(_muted(
            f"A backup of all clients is saved automatically once a day when the app opens, and before every "
            f"import, delete and restore. The latest {svc.db.BACKUPS_KEPT} are kept."))
        self.backup_status = _muted("")
        bak.body.addWidget(self.backup_status)
        brow = QHBoxLayout()
        brow.setSpacing(8)
        now = QPushButton("Back up now")
        now.clicked.connect(self.backup_now)
        restore = QPushButton("Restore previous data…")
        restore.clicked.connect(self.restore_backup)
        folder = QPushButton("Open backups folder")
        folder.setObjectName("Ghost")
        folder.clicked.connect(self._open_backup_folder)
        for w in (now, restore, folder):
            w.setCursor(Qt.PointingHandCursor)
            brow.addWidget(w)
        brow.addStretch()
        bak.body.addLayout(brow)
        lay.addWidget(bak)
        lay.addStretch()
        return tab

    # --- shared tracker ------------------------------------------------------------------------------

    sync_requested = Signal(bool)  # ask the main window to read the shared trackers now (True: even if unchanged)

    def _create_shared_card(self) -> Card:
        card = Card()
        card.body.addWidget(_title("Shared tracker (OneDrive)"))
        card.body.addWidget(_muted(
            "Keep a client's records in one Excel workbook in a shared OneDrive folder, so everyone with access works "
            "from the same data. People edit the workbook in Excel (several at once is fine), and every laptop's app "
            "updates itself from it. Who can edit and who can only view is set by sharing the OneDrive folder. "
            "See the Client Guide, section 'Shared tracker'."))
        self.shared_state = QLabel()
        self.shared_state.setWordWrap(True)
        self.shared_state.setTextFormat(Qt.RichText)
        self.shared_state.setTextInteractionFlags(Qt.TextSelectableByMouse)
        card.body.addWidget(self.shared_state)
        row = QHBoxLayout()
        row.setSpacing(8)
        self.shared_buttons: dict[str, QPushButton] = {}
        for key, text, tip, slot in (
                ("create", "Create shared tracker…", "Save this client's records as a new shared workbook in your "
                 "OneDrive folder, then share the folder with your team", self.create_shared),
                ("link", "Use a shared tracker…", "Connect this client to a shared workbook someone already created "
                 "(in a OneDrive folder synced to this laptop)", self.link_shared),
                ("open", "Open in Excel", "Open the shared workbook in Excel", self._open_shared_file),
                ("sync", "Update now", "Read the shared workbook again now", lambda: self.sync_requested.emit(True)),
                ("apply", "Apply removal", "The workbook has far fewer records than the app: remove them from the "
                 "app too", self._apply_removal),
                ("sender", "Send reminders from this laptop", "Make this laptop the one that emails this client's "
                 "reminders and escalations (only one laptop sends, so nobody gets duplicates)", self._claim_sender),
                ("warnings", "Rows to check…", "Rows in the workbook with missing or unusual values",
                 self._show_shared_warnings),
                ("unlink", "Stop sharing", "Disconnect this client from the shared workbook (the workbook is not "
                 "deleted; the app keeps the last synced data)", self.unlink_shared)):
            b = QPushButton(text)
            b.setToolTip(tip)
            b.setCursor(Qt.PointingHandCursor)
            b.clicked.connect(slot)
            if key == "create":
                b.setObjectName("Primary")
            if key == "unlink":
                b.setObjectName("Ghost")
            self.shared_buttons[key] = b
            row.addWidget(b)
        row.addStretch()
        card.body.addLayout(row)
        return card

    def _refresh_shared(self) -> None:
        from .. import shared as S
        cid = self.svc.client_id
        b = self.shared_buttons
        if cid is None:
            self.shared_state.setText("Choose a client in the sidebar to set up or check its shared tracker.")
            for key, btn in b.items():
                btn.setVisible(key in ("create", "link"))
                btn.setEnabled(False)
            return
        st = S.status(self.svc.db, cid)
        linked = st.path is not None
        for key, btn in b.items():
            btn.setEnabled(True)
            btn.setVisible(key in ("create", "link") if not linked else key not in ("create", "link"))
        if not linked:
            self.shared_state.setText(f"<b>{_html(self.svc.client_name(cid))}</b> is not shared: its records are "
                                      "kept on this laptop only.")
            return
        me = S.computer_name()
        sender = ("<b>this laptop</b>" if st.sender.upper() == me.upper() else
                  f"<b>{_html(st.sender)}</b> (another laptop)" if st.sender else
                  "<b>no laptop yet</b>: click 'Send reminders from this laptop' on the laptop that should send them")
        lines = [f"<b>{_html(self.svc.client_name(cid))}</b> uses the shared tracker:<br>{_html(str(st.path))}",
                 f"Last updated: {_since(st.synced) or 'not yet'}",
                 f"Reminder emails are sent by {sender}."]
        if st.sender.upper() == me.upper() and self.svc.db.get_setting("notify_enabled") != "1":
            lines.append("⚠ Automatic emails are off on this laptop: turn them on in Notifications.")
        if st.error:
            lines.append(f"⚠ {_html(st.error)}")
        if st.held:
            lines.append(f"⚠ {_html(st.held)}")
        if st.warnings:
            lines.append(f"{plural(len(st.warnings), 'row')} in the workbook need attention (click 'Rows to check').")
        self.shared_state.setText("<br>".join(lines))
        b["apply"].setVisible(bool(st.held))
        b["warnings"].setVisible(bool(st.warnings))
        b["sender"].setVisible(st.sender.upper() != me.upper())

    def create_shared(self) -> None:
        from .. import shared as S
        cid = self.require_client("create a shared tracker")
        if cid is None:
            return
        client = self.svc.client_name(cid)
        safe = "".join(ch for ch in client if ch not in '\\/:*?"<>|').strip()
        start = os.environ.get("OneDriveCommercial") or os.environ.get("OneDrive") or ""
        name = str(Path(start) / f"Immigration Tracker - {safe}.xlsx") if start else f"Immigration Tracker - {safe}.xlsx"
        QMessageBox.information(
            self, "Create shared tracker",
            "Save the workbook in its own folder inside your organisation's OneDrive (for example a new folder "
            f"'Immigration Tracker - {safe}'). You then share that folder with your team: 'Can edit' for people "
            "who update records, 'Can view' for everyone else.\n\nThis laptop becomes the one that sends the "
            "reminder emails; you can change that later.")
        path, _ = QFileDialog.getSaveFileName(self, f"Create shared tracker for {client}", name,
                                              "Excel workbook (*.xlsx)")
        if not path:
            return
        QApplication.setOverrideCursor(Qt.WaitCursor)
        try:
            self.svc.db.backup("before-shared")
            S.create(self.svc.db, cid, path, self.svc._today, self.svc.lifespan_years)
            S.sync_client(self.svc.db, cid, force=True, today=self.svc._today)
        except PermissionError:
            QApplication.restoreOverrideCursor()
            QMessageBox.critical(self, "Not created", "The file is open in another program (probably Excel). "
                                 "Close it, or choose another name, and try again.")
            return
        except OSError as exc:
            QApplication.restoreOverrideCursor()
            QMessageBox.critical(self, "Not created", f"The workbook could not be saved.\n\nDetails: {exc}")
            return
        QApplication.restoreOverrideCursor()
        self.data_changed.emit()
        in_onedrive = "onedrive" in path.lower()
        QMessageBox.information(
            self, "Shared tracker created",
            f"{client}'s records are now kept in:\n{path}\n\nNext steps:\n"
            "1. In File Explorer, right-click the folder that holds the workbook → Share. Give 'Can edit' to the "
            "people who update records and 'Can view' to everyone else.\n"
            "2. Each person opens the shared folder in OneDrive on the web and clicks 'Add shortcut to My files', so "
            "it syncs to their laptop.\n"
            "3. In their app: add the client, then Data & Settings → Import & backups → Use a shared tracker…\n\n"
            "From now on, records are changed in Excel. Click 'Open in Excel' to start."
            + ("" if in_onedrive else "\n\n⚠ This folder doesn't look like a OneDrive folder. Others can only "
               "use the workbook once it is in a shared OneDrive folder."))

    def link_shared(self) -> None:
        from .. import shared as S
        cid = self.require_client("use a shared tracker")
        if cid is None:
            return
        client = self.svc.client_name(cid)
        start = os.environ.get("OneDriveCommercial") or os.environ.get("OneDrive") or ""
        path, _ = QFileDialog.getOpenFileName(self, f"Shared tracker for {client}", start,
                                              "Excel workbook (*.xlsx *.xlsm)")
        if not path:
            return
        QApplication.setOverrideCursor(Qt.WaitCursor)
        try:
            rep = S.read(Path(path))
        except ImportFailed as exc:
            QApplication.restoreOverrideCursor()
            QMessageBox.warning(self, "Not connected", str(exc))
            return
        except Exception as exc:
            QApplication.restoreOverrideCursor()
            QMessageBox.critical(self, "Not connected", f"The workbook could not be read.\n\nDetails: {exc}")
            return
        QApplication.restoreOverrideCursor()
        found = [plural(len(rep.positions), "EQ position"), plural(len(rep.cerpacs), "CERPAC"),
                 *(plural(len(recs), R.PERMITS[s].short) for s, recs in rep.permits.items())]
        has_data = self.svc.db.has_records(cid)
        if QMessageBox.question(
                self, "Use this shared tracker?",
                f"The workbook has {', '.join(found)}.\n\nFrom now on {client}'s records come from this workbook "
                "and are changed in Excel."
                + (f" The records {client} has in the app now are replaced by the workbook's (a backup is saved "
                   "first)." if has_data else "")
                + "\n\nReminder emails stay with the laptop that already sends them; this laptop only sends them "
                "if you click 'Send reminders from this laptop'.",
                QMessageBox.Yes | QMessageBox.Cancel, QMessageBox.Yes) != QMessageBox.Yes:
            return
        QApplication.setOverrideCursor(Qt.WaitCursor)
        try:
            self.svc.db.backup("before-shared")
            S.link(self.svc.db, cid, path)
            res = S.sync_client(self.svc.db, cid, force=True, confirm_removal=True, today=self.svc._today)
        finally:
            QApplication.restoreOverrideCursor()
        self.data_changed.emit()
        if res.error:
            QMessageBox.warning(self, "Connected, but not read yet", res.error)
        else:
            self.message.emit(f"{client} now uses the shared tracker {Path(path).name}.")

    def unlink_shared(self) -> None:
        from .. import shared as S
        cid = self.svc.client_id
        if cid is None or QMessageBox.question(
                self, "Stop sharing?",
                f"{self.svc.client_name(cid)} will no longer follow the shared workbook. The app keeps the records "
                "as they were last synced and you can edit them in the app again. The workbook itself is not "
                "changed or deleted, and other people's apps are not affected.",
                QMessageBox.Yes | QMessageBox.Cancel, QMessageBox.Cancel) != QMessageBox.Yes:
            return
        S.unlink(self.svc.db, cid)
        self.data_changed.emit()
        self.message.emit("Stopped using the shared tracker.")

    def _open_shared_file(self) -> None:
        from .. import shared as S
        path = S.shared_path(self.svc.db, self.svc.client_id)
        if path is not None:
            open_shared(path)

    def _apply_removal(self) -> None:
        from .. import shared as S
        cid = self.svc.client_id
        st = S.status(self.svc.db, cid)
        if not st.held or QMessageBox.warning(
                self, "Remove records?", f"{st.held}\n\nRemove them from the app now? A backup is saved first.",
                QMessageBox.Yes | QMessageBox.Cancel, QMessageBox.Cancel) != QMessageBox.Yes:
            return
        S.sync_client(self.svc.db, cid, confirm_removal=True, today=self.svc._today)
        self.data_changed.emit()

    def _claim_sender(self) -> None:
        from .. import shared as S
        path = S.shared_path(self.svc.db, self.svc.client_id)
        if path is None:
            return
        current = S.sender_of(path)
        if QMessageBox.question(
                self, "Send reminders from this laptop?",
                "This laptop will send this client's reminder and escalation emails"
                + (f" instead of {current}" if current else "") + ". Only one laptop sends them, so nobody gets "
                "the same email twice.\n\nThis laptop needs the client's team, the email settings and 'Send "
                "notification emails automatically' set up in Notifications.",
                QMessageBox.Yes | QMessageBox.Cancel, QMessageBox.Yes) != QMessageBox.Yes:
            return
        try:
            S.claim_sender(path)
        except OSError as exc:
            QMessageBox.critical(self, "Not changed", f"The sender file next to the workbook could not be written."
                                 f"\n\nDetails: {exc}")
            return
        self.svc.db.log_activity("Reminder sender changed", detail=f"{S.computer_name()} sends the reminders for "
                                 f"{self.svc.client_name(self.svc.client_id)}", client_id=self.svc.client_id)
        self._refresh_shared()
        self.message.emit("This laptop now sends this client's reminders.")

    def _show_shared_warnings(self) -> None:
        from .. import shared as S
        st = S.status(self.svc.db, self.svc.client_id)
        box = QMessageBox(QMessageBox.Information, "Rows to check in the shared tracker",
                          f"{plural(len(st.warnings), 'row')} in the workbook have missing or unusual values. They are "
                          "used as they are; fix them in Excel. Click 'Show Details' to see them.", parent=self)
        box.setDetailedText("\n".join(st.warnings))
        box.exec()

    def _refresh_backup_status(self) -> None:
        backups = self.svc.db.backups()
        if backups:
            latest = self._backup_label(backups[0])
            self.backup_status.setText(f"{plural(len(backups), 'backup')} available · latest: {latest}")
        else:
            self.backup_status.setText("No backups yet.")

    @staticmethod
    def _backup_label(p: Path) -> str:
        parts = p.stem.split("-")  # tracker-YYYYMMDD-HHMMSS-reason
        try:
            when = datetime.strptime(parts[1] + parts[2], "%Y%m%d%H%M%S").strftime("%d %b %Y, %H:%M")
        except (IndexError, ValueError):
            return p.stem
        reason = " ".join(parts[3:]) or "backup"
        return f"{when}  ·  {reason.capitalize()}"

    def backup_now(self) -> None:
        try:
            path = self.svc.db.backup("manual")
        except (OSError, sqlite3.Error) as exc:
            QMessageBox.critical(self, "Backup failed", f"The backup could not be saved.\n\nDetails: {exc}")
            return
        self._refresh_backup_status()
        self.message.emit(f"Backup saved: {path.name}")

    def _open_backup_folder(self) -> None:
        folder = self.svc.db.backup_dir
        folder.mkdir(parents=True, exist_ok=True)
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder)))

    def _create_preferences_tab(self, svc) -> QWidget:
        """Create Preferences tab."""
        tab = QWidget()
        lay = QVBoxLayout(tab)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(16)

        st = Card()
        st.body.addWidget(_title("General"))
        form = QGridLayout()
        form.setHorizontalSpacing(16)
        form.setVerticalSpacing(12)
        
        lbl = QLabel("Theme")
        lbl.setObjectName("FormLabel")
        self.theme = QComboBox()
        self.theme.addItems(["Light", "Dark"])
        self.theme.setCurrentText(svc.db.get_setting("theme").title())
        self.theme.currentTextChanged.connect(self._theme)
        
        self.theme.setAccessibleName("Theme")

        lbl2 = QLabel("Dashboard milestone window")
        lbl2.setObjectName("FormLabel")
        self.window_spin = QSpinBox()
        self.window_spin.setRange(7, 730)
        self.window_spin.setSuffix(" days")
        self.window_spin.setAccessibleName("Dashboard milestone window in days")
        try:
            self.window_spin.setValue(int(svc.db.get_setting("alert_window_days") or 90))
        except ValueError:
            self.window_spin.setValue(90)
        self._window_timer = debounced(self, 600, lambda: self._window(self.window_spin.value()))
        self.window_spin.valueChanged.connect(lambda _: self._window_timer.start())
        window_hint = _muted("How far ahead the dashboard's “Upcoming milestones” looks by default.")

        lbl4 = QLabel("Maximum EQ lifespan")
        lbl4.setObjectName("FormLabel")
        self.lifespan_spin = QSpinBox()
        self.lifespan_spin.setRange(2, 10)
        self.lifespan_spin.setSuffix(" years")
        self.lifespan_spin.setAccessibleName("Maximum EQ lifespan in years")
        self.lifespan_spin.setValue(svc.lifespan_years)
        self.lifespan_spin.setToolTip("Counted from the first grant date. An EQ whose expiry reaches this "
                                      "lifespan is in its final term and cannot be renewed.")
        self._lifespan_timer = debounced(self, 600, lambda: self._lifespan(self.lifespan_spin.value()))
        self.lifespan_spin.valueChanged.connect(lambda _: self._lifespan_timer.start())
        lifespan_hint = _muted("From the first grant. Drives the Renewal column on the EQ Positions page "
                               "(renewable, final term or non-renewable).")
        lbl3 = QLabel("Data file")
        lbl3.setObjectName("FormLabel")
        path = QLabel(svc.db.path)
        path.setObjectName("Muted")
        path.setTextInteractionFlags(Qt.TextSelectableByMouse)

        form.addWidget(lbl, 0, 0)
        form.addWidget(self.theme, 0, 1)
        form.addWidget(lbl2, 1, 0)
        form.addWidget(self.window_spin, 1, 1)
        form.addWidget(window_hint, 1, 2)
        form.addWidget(lbl4, 2, 0)
        form.addWidget(self.lifespan_spin, 2, 1)
        form.addWidget(lifespan_hint, 2, 2)
        form.addWidget(lbl3, 3, 0)
        form.addWidget(path, 3, 1, 1, 2)
        form.setColumnStretch(2, 1)
        st.body.addLayout(form)
        lay.addWidget(st)

        cards = Card()
        cards.body.addWidget(_title("Dashboard cards"))
        cards.body.addWidget(_muted(
            "Choose the headline cards at the top of the dashboard in the All, EQ and CERPAC views. The TWP and "
            "Business visa views always show their own cards (with In country instead of Vacant)."))
        boxes = QHBoxLayout()
        boxes.setSpacing(18)
        self.card_boxes: dict[str, QCheckBox] = {}
        chosen = dashboard_cards(svc.db)
        for key, label in DASHBOARD_CARDS:
            box = QCheckBox(label)
            box.setChecked(key in chosen)
            box.toggled.connect(lambda _=False, k=key: self._cards_changed(k))
            self.card_boxes[key] = box
            boxes.addWidget(box)
        boxes.addStretch()
        cards.body.addLayout(boxes)
        lay.addWidget(cards)
        lay.addStretch()
        return tab

    def _cards_changed(self, key: str) -> None:
        keys = [k for k, b in self.card_boxes.items() if b.isChecked()]
        if not keys:  # at least one card: tick the one just unticked again
            box = self.card_boxes[key]
            box.blockSignals(True)
            box.setChecked(True)
            box.blockSignals(False)
            self.message.emit("Keep at least one dashboard card.")
            return
        self.svc.db.set_setting("dashboard_cards", ",".join(keys))
        self.data_changed.emit()
        self.message.emit("Dashboard cards updated.")

    def _create_rules_tab(self, svc) -> QWidget:
        """Create Rules tab."""
        tab = QWidget()
        lay = QVBoxLayout(tab)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(16)

        rules = Card()
        rules.body.addWidget(_title("Business rules"))
        self.rules_text = QLabel()
        self.rules_text.setObjectName("Muted")
        self.rules_text.setWordWrap(True)
        self.rules_text.setTextFormat(Qt.RichText)
        rules.body.addWidget(self.rules_text)
        lay.addWidget(rules)
        lay.addStretch()
        return tab

    def _theme(self, text: str) -> None:
        self.svc.db.set_setting("theme", text.lower())
        self.theme_changed.emit(text.lower())

    def _window(self, value: int) -> None:
        if self.svc.db.get_setting("alert_window_days") == str(value):
            return
        self.svc.db.set_setting("alert_window_days", str(value))
        self.data_changed.emit()
        self.message.emit(f"Dashboard milestone window set to {value} days.")

    def _lifespan(self, value: int) -> None:
        old = self.svc.lifespan_years
        if old == value:
            return
        self.svc.db.set_setting("quota_lifespan_years", str(value))
        self.svc.db.log_activity("Edited", detail="Business rule changed", field="maximum EQ lifespan",
                                 old_value=f"{old} years", new_value=f"{value} years")
        self.data_changed.emit()
        self.message.emit(f"Maximum EQ lifespan set to {value} years; renewal states recalculated.")

    def refresh(self) -> None:
        n = self.svc.lifespan_years
        if self.lifespan_spin.value() != n and not self._lifespan_timer.isActive():
            self.lifespan_spin.blockSignals(True)
            self.lifespan_spin.setValue(n)
            self.lifespan_spin.blockSignals(False)
        self._refresh_reminder_rules()
        self._refresh_backup_status()
        self._refresh_shared()
        self._refresh_notifications()
        rows = [
            ("EQ expiry", "Most recent FMI approval + 2 years (one day less for positions marked “expires the day before”)"),
            ("EQ notification", "12 months before EQ expiry (email notice)"),
            ("EQ blackout", "Closes 6 months before EQ expiry: no new expat or CERPAC renewal on the EQ"),
            ("Heads-up", "8 months before EQ expiry (2 months before blackout)"),
            ("CERPAC notifications", "4 months and 1 month before CERPAC expiry (email notices)"),
            ("Lifespan end", f"First grant + {n} years (maximum EQ lifespan, set in Preferences)"),
            ("Renewal", "Renewable if EQ expiry is before the lifespan end; otherwise Final term (active, "
                        "cannot be renewed once expired). Expired records show Expired – renewable or "
                        "Expired – non-renewable"),
            *((f"{p.short} departure", f"Arrival date + {p.stay_days} days (maximum stay); email notice {p.notice_days} "
               f"days before. While no arrival is recorded, the notice is {p.notice_days} days before the expiry")
              for p in R.PERMIT_TYPES),
            ("Overstay", "TWP or business visa: the expected departure has passed and no actual departure is recorded"),
            ("Expires before departure", "TWP or business visa: the document expires before the expected departure; "
                                         "confirm the permitted stay"),
            ("Shelf life", "Whole months to the lifespan end (renewable) or to EQ expiry (final term)"),
        ]
        self.rules_text.setText("<table cellspacing='0' cellpadding='3'>" + "".join(
            f"<tr><td style='padding-right:16px'><b>{k}</b></td><td>{v}</td></tr>" for k, v in rows) + "</table>")
        # Keep the Clients tab on the client chosen in the sidebar (and refresh member counts).
        self._reload_clients(select_id=self.svc.client_id)

    def import_excel(self) -> None:
        cid = self.require_client("import a workbook")
        if cid is None or self.shared_block([cid]):
            return
        client = self.svc.client_name(cid)
        path, _ = QFileDialog.getOpenFileName(self, f"Import Excel tracker into {client}", "",
                                              "Excel workbook (*.xlsx *.xlsm)")
        if not path:
            return
        QApplication.setOverrideCursor(Qt.WaitCursor)
        try:
            rep = import_workbook(path)
        except ImportFailed as exc:
            QApplication.restoreOverrideCursor()
            QMessageBox.warning(self, "Import not completed", str(exc))
            return
        except Exception as exc:  # unexpected parser failure: keep the app running, data untouched
            QApplication.restoreOverrideCursor()
            QMessageBox.critical(self, "Import failed", "The workbook could not be read. Your current data has not "
                                 f"been changed.\n\nDetails: {exc}")
            return
        QApplication.restoreOverrideCursor()

        db = self.svc.db
        source = Path(path).name
        plan = plan_import(db.eq_positions(cid), rep.positions, db.cerpacs(cid), rep.cerpacs,
                           {s: db.permits(s, cid) for s in rep.permits}, rep.permits)
        found = [plural(len(rep.positions), "EQ position"), plural(len(rep.cerpacs), "CERPAC"),
                 *(plural(len(recs), R.PERMITS[s].short) for s, recs in rep.permits.items())]
        found_text = ", ".join(found[:-1]) + " and " + found[-1]
        has_data = db.has_records(cid)
        remove_missing = False
        if not has_data:
            box = QMessageBox(
                QMessageBox.Question, "Import workbook?",
                f"Import {found_text} from {source} into {client}?\n\nEach expat on the sheet becomes a "
                "CERPAC record linked to the EQ position they hold; rows marked Vacant become vacant positions."
                + (f"\n\n{plural(len(rep.warnings), 'row')} need{'s' if len(rep.warnings) == 1 else ''} "
                   "attention (missing or unusual dates). They are imported as they are; click 'Show Details' to "
                   "see them, then fix them in the app or in Excel." if rep.warnings else ""),
                QMessageBox.Yes | QMessageBox.Cancel, self)
            box.button(QMessageBox.Yes).setText("Import")
            if rep.warnings:
                box.setDetailedText("\n".join(rep.warnings))
            if box.exec() != QMessageBox.Yes:
                return
        if has_data:
            if not plan.has_changes:
                QMessageBox.information(self, "Already up to date",
                                        f"Every record in {source} already matches {client}. Nothing was changed.")
                return
            lines = [f"Importing into {client}.",
                     f"{source} contains {found_text}.", "",
                     f"EQ positions: {plan.count(NEW)} new, {plan.count(UPDATED)} updated, "
                     f"{plan.count(UNCHANGED)} unchanged, {plan.count(NOT_IN_FILE)} in the app but not in this file.",
                     f"CERPACs: {plan.count(NEW, CERPAC)} new, {plan.count(UPDATED, CERPAC)} updated, "
                     f"{plan.count(UNCHANGED, CERPAC)} unchanged, {plan.count(NOT_IN_FILE, CERPAC)} in the app but "
                     "not in this file.",
                     *(f"{R.PERMITS[s].plural}: {plan.count(NEW, s)} new, {plan.count(UPDATED, s)} updated, "
                       f"{plan.count(UNCHANGED, s)} unchanged, {plan.count(NOT_IN_FILE, s)} in the app but not in this "
                       "file." for s in plan.permits),
                     "", "Update and add: apply changes and add new records. Records that are only in the app "
                         "are kept, and notes added in the app are kept."]
            if plan.not_in_file:
                lines.append(f"Replace: the same, but also remove the {plural(plan.not_in_file, 'record')} that "
                             f"{'is' if plan.not_in_file == 1 else 'are'} not in this file.")
            lines += ["", "A backup is saved first, so you can undo this with 'Restore previous data'. "
                          "Click 'Show Details' to see every change."]
            box = QMessageBox(QMessageBox.Question, "Import into existing data", "\n".join(lines), parent=self)
            update_btn = box.addButton("Update and add", QMessageBox.AcceptRole)
            replace_btn = box.addButton("Replace", QMessageBox.DestructiveRole) if plan.not_in_file else None
            box.addButton(QMessageBox.Cancel)
            box.setDefaultButton(update_btn)
            box.setDetailedText("\n".join(c.describe() for c in plan.changes()))
            box.exec()
            clicked = box.clickedButton()
            if clicked not in (update_btn, replace_btn) or clicked is None:
                return
            remove_missing = clicked is replace_btn
            if remove_missing and QMessageBox.warning(
                    self, "Remove records?", f"{plural(plan.not_in_file, 'record')} that "
                    f"{'is' if plan.not_in_file == 1 else 'are'} not in {source} will be removed from the app. "
                    "Continue?", QMessageBox.Yes | QMessageBox.Cancel,
                    QMessageBox.Cancel) != QMessageBox.Yes:
                return
        QApplication.setOverrideCursor(Qt.WaitCursor)
        try:
            db.backup("before-import")
            counts = apply_import(db, plan, remove_missing, source, client_id=cid)
        except (sqlite3.Error, OSError) as exc:
            QApplication.restoreOverrideCursor()
            QMessageBox.critical(self, "Import failed", "The data could not be saved, so nothing was changed."
                                 f"\n\nDetails: {exc}")
            return
        QApplication.restoreOverrideCursor()
        self.data_changed.emit()
        def part(c: dict) -> str:
            return (f"{c[NEW]} added, {c[UPDATED]} updated, {c[UNCHANGED]} unchanged"
                    + (f", {c['Removed']} removed" if remove_missing else "")
                    + (f", {c['Kept']} kept that are not in the file" if c["Kept"] else ""))
        summary = " ".join([f"EQ positions: {part(counts)}.", f"CERPACs: {part(counts['CERPACs'])}.",
                            *(f"{R.PERMITS[s].plural}: {part(counts[s])}." for s in plan.permits)])
        self.message.emit(f"Imported {source}: {summary}")
        done = QMessageBox(QMessageBox.Information, "Import complete",
                           f"Imported {source} into {client}: {summary}\n\nEvery change is listed in Activity History."
                           + (f"\n\n{plural(len(rep.warnings), 'row')} need{'s' if len(rep.warnings) == 1 else ''} "
                              "attention: click 'Show Details' to see which." if rep.warnings else ""),
                           parent=self)
        if rep.warnings:
            done.setDetailedText("\n".join(rep.warnings))
        done.exec()

    def restore_backup(self) -> None:
        db = self.svc.db
        backups = db.backups()
        if not backups:
            QMessageBox.information(self, "No backups yet", "Backups are saved automatically once a day and before "
                                    "every import, delete and restore. You can also click “Back up now”.")
            return
        labels = [self._backup_label(p) for p in backups]
        choice, ok = QInputDialog.getItem(self, "Restore previous data", "Restore all data as it was on:",
                                          labels, 0, False)
        if not ok:
            return
        source = backups[labels.index(choice)]
        if QMessageBox.warning(self, "Restore this backup?",
                               f"All clients' records, teams and settings will be replaced by the backup from "
                               f"{choice.split('  ·  ')[0]}.\n\nThe current data is backed up first, so you can "
                               "switch back if needed.",
                               QMessageBox.Yes | QMessageBox.Cancel, QMessageBox.Cancel) != QMessageBox.Yes:
            return
        QApplication.setOverrideCursor(Qt.WaitCursor)
        try:
            db.backup("before-restore")
            db.restore(source)
        except (sqlite3.Error, OSError) as exc:
            QApplication.restoreOverrideCursor()
            QMessageBox.critical(self, "Restore failed", f"The backup could not be restored. Nothing was changed."
                                 f"\n\nDetails: {exc}")
            return
        QApplication.restoreOverrideCursor()
        self.data_changed.emit()
        self.theme_changed.emit(db.get_setting("theme"))
        QMessageBox.information(self, "Data restored", f"The data from {choice.split('  ·  ')[0]} has been restored.")

    def export_excel(self) -> None:
        cid = self.require_client("export a workbook")
        if cid is None:
            return
        client = self.svc.client_name(cid)
        safe = "".join(ch for ch in client if ch not in '\\/:*?"<>|').strip()
        name = f"Expatriate Quota, CERPAC, TWP & Visa Tracker - {safe} {self.svc.today:%Y-%m-%d}.xlsx"
        path, _ = QFileDialog.getSaveFileName(self, f"Export {client} to Excel", name, "Excel workbook (*.xlsx)")
        if not path:
            return
        QApplication.setOverrideCursor(Qt.WaitCursor)
        try:
            export_workbook(path, self.svc.db.eq_positions(cid), self.svc.db.cerpacs(cid), self.svc.lifespan_years,
                            {s: self.svc.db.permits(s, cid) for s in R.PERMITS})
        except PermissionError:
            QApplication.restoreOverrideCursor()
            QMessageBox.critical(self, "Export failed", "The file is open in another program (probably Excel). "
                                 "Close it and try again.")
            return
        except OSError as exc:
            QApplication.restoreOverrideCursor()
            QMessageBox.critical(self, "Export failed", f"The file could not be saved.\n\nDetails: {exc}")
            return
        QApplication.restoreOverrideCursor()
        self.message.emit(f"Exported {client} to {Path(path).name}.")
        box = QMessageBox(QMessageBox.Information, "Export complete", f"Saved to:\n{path}", parent=self)
        open_btn = box.addButton("Open folder", QMessageBox.ActionRole)
        box.addButton(QMessageBox.Ok)
        box.exec()
        if box.clickedButton() is open_btn:
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(Path(path).parent)))


# --- Activity History -------------------------------------------------------

_ITEM_LABELS = {ITEM_EQ: "EQ position", ITEM_CERPAC: "CERPAC", ITEM_MILESTONE: "Milestone", ITEM_CLIENT: "Client",
                ITEM_MEMBER: "Team member", **{ITEM_PERMIT[p.source]: p.short for p in R.PERMIT_TYPES}}


class ActivityHistoryPage(Page):
    title = "Activity History"
    subtitle = "Every addition, change, deletion, import and restore · newest first · read-only"
    LIMIT = 2000

    def __init__(self, svc, tokens):
        super().__init__(svc, tokens)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(24, 20, 24, 24)
        lay.setSpacing(14)

        bar = QHBoxLayout()
        bar.setSpacing(8)
        self.search = QLineEdit()
        self.search.setObjectName("Search")
        self.search.setPlaceholderText("Search by item, field, value, action or user…")
        self.search.setClearButtonEnabled(True)
        self.search.setAccessibleName("Search activity")
        self._search_timer = debounced(self, 250, self.refresh)
        self.search.textChanged.connect(lambda _: self._search_timer.start())
        bar.addWidget(self.search, 1)

        self.kind = QComboBox()
        self.kind.setAccessibleName("Filter activity by type")
        for label, value in (("All changes", ""), ("EQ positions", ITEM_EQ), ("CERPACs", ITEM_CERPAC),
                             *((p.plural, ITEM_PERMIT[p.source]) for p in R.PERMIT_TYPES),
                             ("Milestone status", ITEM_MILESTONE),
                             ("Clients & teams", f"{ITEM_CLIENT},{ITEM_MEMBER}")):
            self.kind.addItem(label, value)
        self.kind.currentIndexChanged.connect(lambda _: self.refresh())
        bar.addWidget(self.kind)
        self.count = QLabel()
        self.count.setObjectName("Muted")
        bar.addWidget(self.count)
        bar.addStretch()
        lay.addLayout(bar)

        columns = [
            Column("Client", lambda r: svc.client_name(r["client_id"]) or "All clients", width=160),
            Column("When", lambda r: _format_timestamp(r["at"]), width=150),
            Column("By", lambda r: r["by_user"] or "—", width=110),
            Column("Action", lambda r: r["action"], "pill", width=150),
            Column("Type", lambda r: _ITEM_LABELS.get(r["item_type"], r["item_type"] or "—"), width=120),
            Column("Item", lambda r: r["item_id"] or "—", width=240),
            Column("Field", lambda r: (r["field"] or "").replace("_", " "), width=140),
            Column("Old value", lambda r: r["old_value"] or "—", width=150),
            Column("New value", lambda r: r["new_value"] or "—", width=150),
            Column("Detail", lambda r: r["detail"] or "—", width=300),
        ]
        card = Card(padding=0)
        self.model = RowTableModel(columns, tokens, lambda: svc.today)
        self.table = DataTable(self.model, tokens, "Activity history")
        self.table.setSortingEnabled(False)  # always newest first, as returned by the database
        self.table.proxy.sort(-1)
        self.empty = EmptyState("No activity yet", "Changes you make in the app are listed here.")
        self.stack = QStackedLayout()
        self.stack.addWidget(self.table)
        self.stack.addWidget(self.empty)
        card.body.addLayout(self.stack)
        lay.addWidget(card, 1)

    def refresh(self) -> None:
        text = self.search.text().strip()
        logs = self.svc.db.activity_logs(text, self.kind.currentData() or "", limit=self.LIMIT,
                                         client_id=self.svc.client_id)
        self.model.set_rows(list(logs))
        self.table.setColumnHidden(0, self.svc.client_id is not None)
        filtered = bool(text or self.kind.currentData())
        self.count.setText(plural(len(logs), "entry", "entries")
                           + (f" (latest {self.LIMIT})" if len(logs) >= self.LIMIT else ""))
        if not logs:
            self.empty.set_text("No matching entries" if filtered else "No activity yet",
                                "Try a different search or filter." if filtered else
                                "Additions, edits, deletions, imports and status changes are listed here.")
        self.stack.setCurrentIndex(0 if logs else 1)

    def set_tokens(self, tokens):
        super().set_tokens(tokens)
        self.table.set_tokens(tokens)


def _format_timestamp(ts: str) -> str:
    """ISO timestamp -> '23-Nov-2026 14:05'."""
    try:
        return datetime.fromisoformat(ts).strftime("%d-%b-%Y %H:%M")
    except (ValueError, TypeError):
        return ts or "—"


