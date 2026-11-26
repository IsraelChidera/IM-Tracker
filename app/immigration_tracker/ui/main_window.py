"""Main window: sidebar navigation, top bar, page stack, status bar."""
from __future__ import annotations

from PySide6.QtCore import QDate, Qt, QTimer
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtWidgets import (QApplication, QButtonGroup, QComboBox, QFrame, QHBoxLayout, QLabel, QLineEdit,
                               QMainWindow, QPushButton, QStackedWidget, QVBoxLayout, QWidget)

from .. import __version__, shared
from ..db import Database
from ..notifications import run_alerts
from ..services import TrackerService
from .pages import ActivityHistoryPage, AlertsPage, BusinessVisaPage, CerpacPage, DashboardPage, DataPage, EQPage, TWPPage
from .theme import DARK, LIGHT, apply_palette, stylesheet
from .widgets import ElidedLabel, polish_dropdowns, run_in_background, wait_for_background_jobs

NAV = [
    ("dashboard", "Dashboard", DashboardPage),
    ("eq", "EQ Positions", EQPage),
    ("cerpac", "CERPAC", CerpacPage),
    ("twp", "TWP", TWPPage),
    ("visa", "Business Visa", BusinessVisaPage),
    ("alerts", "Milestones", AlertsPage),
    ("activity", "Activity History", ActivityHistoryPage),
    ("data", "Data & Settings", DataPage),
]
ALL_CLIENTS = -1  # client dropdown value for the combined view
ALERT_CHECK_MS = 60 * 60_000
SYNC_CHECK_MS = 30_000


class MainWindow(QMainWindow):
    def __init__(self, svc: TrackerService):
        super().__init__()
        polish_dropdowns(QApplication.instance())
        self.svc = svc
        self.tokens = DARK if svc.db.get_setting("theme") == "dark" else LIGHT
        self.setWindowTitle("Immigration Tracker — Expatriate Quota, CERPAC, TWP & Business Visa")
        avail = QApplication.primaryScreen().availableGeometry()
        self.resize(min(1440, int(avail.width() * 0.92)), min(900, int(avail.height() * 0.9)))
        # Small enough for a 1280×720 laptop at 125 % scaling; the dashboard reflows below ~1200 px.
        self.setMinimumSize(min(960, avail.width() - 40), min(600, avail.height() - 40))

        root = QWidget()
        h = QHBoxLayout(root)
        h.setContentsMargins(0, 0, 0, 0)
        h.setSpacing(0)
        self.setCentralWidget(root)
        h.addWidget(self._build_sidebar())

        # content
        content = QWidget()
        content.setObjectName("Content")
        cv = QVBoxLayout(content)
        cv.setContentsMargins(0, 0, 0, 0)
        cv.setSpacing(0)
        cv.addWidget(self._build_top_bar())
        self.stack = QStackedWidget()
        cv.addWidget(self.stack, 1)
        h.addWidget(content, 1)
        self.statusBar().setSizeGripEnabled(False)

        self.pages: dict[str, object] = {}
        self._dirty: set[str] = set()  # pages to refresh when they are next shown
        saved = svc.db.get_setting("current_client")
        svc.client_id = int(saved) if saved.isdigit() else None
        svc.client_id = self._valid_client(svc.client_id, prefer_all=saved == "all")
        svc.reload()
        for key, _, cls in NAV:
            page = cls(svc, self.tokens)
            page.data_changed.connect(self.reload)
            page.message.connect(self.show_message)
            self.pages[key] = page
            self.stack.addWidget(page)
        self.pages["dashboard"].navigate.connect(self._navigate)
        self.pages["alerts"].open_record.connect(self._navigate)
        self.pages["data"].theme_changed.connect(self.apply_theme)
        self.pages["data"].client_chosen.connect(self.set_client)

        self._current = "dashboard"
        self.apply_theme(svc.db.get_setting("theme"), refresh=False)
        self.reload()
        self.show_page("dashboard")
        self._shortcuts()

        # Recompute at midnight so TODAY()-based fields stay correct for long-running sessions.
        self._day = QDate.currentDate()
        self._timer = QTimer(self)
        self._timer.timeout.connect(self._tick)
        self._timer.start(60_000)

        # Shared trackers: read each client's shared Excel workbook when it changes (checked every 30 seconds;
        # a check is a quick look at the file's date and size, the workbook is only read when it has changed).
        self._sync_running = False
        self.pages["data"].sync_requested.connect(self.sync_shared)
        QTimer.singleShot(1_500, self.sync_shared)
        self._sync_timer = QTimer(self)
        self._sync_timer.timeout.connect(self.sync_shared)
        self._sync_timer.start(SYNC_CHECK_MS)

        # Reminder emails: shortly after launch, then hourly while the app is open (in the background).
        self._alerts_running = False
        QTimer.singleShot(15_000, self._check_alerts)
        self._alert_timer = QTimer(self)
        self._alert_timer.timeout.connect(self._check_alerts)
        self._alert_timer.start(ALERT_CHECK_MS)

    # --- layout -----------------------------------------------------------------------

    def _build_sidebar(self) -> QFrame:
        side = QFrame()
        side.setObjectName("Sidebar")
        side.setFixedWidth(220)
        sv = QVBoxLayout(side)
        sv.setContentsMargins(14, 22, 14, 14)
        sv.setSpacing(4)
        brand = QLabel("Immigration Tracker")
        brand.setObjectName("Brand")
        sub = QLabel("EQ · CERPAC · TWP · Business Visa")
        sub.setObjectName("BrandSub")
        sv.addWidget(brand)
        sv.addWidget(sub)
        sv.addSpacing(20)
        client_lbl = QLabel("CLIENT")
        client_lbl.setObjectName("SidebarLabel")
        sv.addWidget(client_lbl)
        self.client_switch = QComboBox()
        self.client_switch.setObjectName("ClientSwitch")
        self.client_switch.setAccessibleName("Client")
        self.client_switch.setToolTip("Every page shows this client's data. Choose 'All clients' for a combined "
                                      "overview. Add clients in Data & Settings → Clients.")
        self.client_switch.currentIndexChanged.connect(self._client_switched)
        client_lbl.setBuddy(self.client_switch)
        sv.addWidget(self.client_switch)
        sv.addSpacing(20)
        self.nav_group = QButtonGroup(self)
        self.nav_group.setExclusive(True)
        self.nav_buttons: dict[str, QPushButton] = {}
        for i, (key, label, _) in enumerate(NAV, start=1):
            b = QPushButton(label.replace("&", "&&"))
            b.setObjectName("NavButton")
            b.setCheckable(True)
            b.setCursor(Qt.PointingHandCursor)
            b.setToolTip(f"{label} (Ctrl+{i})")
            b.setAccessibleName(label)
            b.clicked.connect(lambda _=False, k=key: self.show_page(k))
            self.nav_group.addButton(b)
            self.nav_buttons[key] = b
            sv.addWidget(b)
        sv.addStretch()
        foot = QLabel(f"Version {__version__}")
        foot.setObjectName("SidebarFooter")
        foot.setWordWrap(True)
        sv.addWidget(foot)
        return side

    def _build_top_bar(self) -> QFrame:
        top = QFrame()
        top.setObjectName("TopBar")
        top.setFixedHeight(72)
        th = QHBoxLayout(top)
        th.setContentsMargins(24, 10, 24, 10)
        th.setSpacing(14)
        titles = QVBoxLayout()
        titles.setSpacing(2)
        self.page_title = QLabel()
        self.page_title.setObjectName("PageTitle")
        self.page_sub = ElidedLabel()
        self.page_sub.setObjectName("PageSubtitle")
        titles.addWidget(self.page_title)
        titles.addWidget(self.page_sub)
        th.addLayout(titles, 1)
        self.today_chip = QLabel()
        self.today_chip.setObjectName("TodayChip")
        self.today_chip.setToolTip("All dates and statuses are calculated for today")
        th.addWidget(self.today_chip)
        self.theme_btn = QPushButton()
        self.theme_btn.setCursor(Qt.PointingHandCursor)
        self.theme_btn.setToolTip("Switch between the light and dark theme")
        self.theme_btn.clicked.connect(self._toggle_theme)
        th.addWidget(self.theme_btn)
        return top

    def _shortcuts(self) -> None:
        for i, (key, _, _) in enumerate(NAV, start=1):
            QShortcut(QKeySequence(f"Ctrl+{i}"), self, activated=lambda k=key: self.show_page(k))
        QShortcut(QKeySequence.Find, self, activated=self._focus_search)
        QShortcut(QKeySequence.New, self, activated=self._add_on_page)
        QShortcut(QKeySequence.Refresh, self, activated=self._refresh_now)

    def _focus_search(self) -> None:
        page = self.pages[self._current]
        target = getattr(page, "search", None)  # each table has its own search box
        if isinstance(target, QLineEdit):
            target.setFocus()
            target.selectAll()

    def _add_on_page(self) -> None:
        page = self.pages[self._current]
        if isinstance(page, (EQPage, CerpacPage, TWPPage, BusinessVisaPage)):  # Ctrl+N adds a record on the record pages
            page.add()

    def _refresh_now(self) -> None:
        self.reload()
        self.show_message("Refreshed.")

    def show_message(self, text: str) -> None:
        self.statusBar().showMessage(text, 8000)

    # --- data refresh ----------------------------------------------------------------

    def sync_shared(self, force: bool = False) -> None:
        """Mirror changed shared workbooks into the app in the background, then redraw."""
        if self._sync_running or not shared.shared_clients(self.svc.db):
            return
        self._sync_running = True
        path, today = self.svc.db.path, self.svc._today

        def job():
            db = Database(path)
            try:
                return shared.sync_all(db, force=force, today=today)
            finally:
                db.close()

        def done(results, error):
            self._sync_running = False
            if error is not None:
                self.show_message(f"Shared tracker update failed: {error}")
                return
            changed = [cid for cid, r in results if r.changed]
            if changed or force or any(r.error or r.held for _, r in results):
                self.reload()
            for cid, r in results:
                name = self.svc.client_name(cid)
                if r.summary:
                    self.show_message(f"{name}: updated from the shared tracker ({r.summary}).")
                elif r.held:
                    self.show_message(f"{name}: shared tracker update on hold. See Data & Settings → Import & backups.")
                elif force and r.error:
                    self.show_message(f"{name}: {r.error}")
            if force and not any(r.error or r.held or r.summary for _, r in results):
                self.show_message("Shared tracker is up to date.")

        run_in_background(self, job, done)

    def _check_alerts(self) -> None:
        """Send due reminders without blocking the window (Outlook/SMTP can take several seconds)."""
        if self._alerts_running or self.svc.db.get_setting("notify_enabled") != "1":
            return
        self._alerts_running = True
        path, today = self.svc.db.path, self.svc._today

        def job():
            db = Database(path)
            try:
                shared.sync_all(db, today=today)  # send from the latest version of any shared workbook
                return run_alerts(db, TrackerService(db, today))
            finally:
                db.close()

        def done(res, error):
            self._alerts_running = False
            if error is not None:  # a background check must never interrupt the user
                self.show_message(f"Email reminder check failed: {error}")
                return
            if res.sent or res.escalated or res.error:
                self.show_message(f"Email reminders: {res.summary()}")
                self._dirty.add("data")  # Data & Settings → Notifications shows the sent log
                if self._current == "data":
                    self._refresh_page("data")

        run_in_background(self, job, done)

    def _tick(self) -> None:
        if QDate.currentDate() != self._day:
            self._day = QDate.currentDate()
            self.reload()

    def reload(self) -> None:
        """Recalculate after any change. Only the visible page is redrawn now; others when next opened."""
        self.svc.client_id = self._valid_client(self.svc.client_id, prefer_all=self.svc.client_id is None)
        self.svc.reload()
        self._fill_clients()
        self.today_chip.setText(f"Today · {self.svc.today:%d %b %Y}")
        self._dirty = set(self.pages)
        self._refresh_page(self._current)

    def _refresh_page(self, key: str) -> None:
        page = self.pages[key]
        QApplication.setOverrideCursor(Qt.WaitCursor)
        try:
            page.refresh()
        finally:
            QApplication.restoreOverrideCursor()
        self._dirty.discard(key)

    # --- current client -------------------------------------------------------------

    def _valid_client(self, cid: int | None, prefer_all: bool = False) -> int | None:
        """An active client id, or None for 'All clients' (only offered when there are several)."""
        ids = [c.id for c in self.svc.db.clients()]
        if cid in ids:
            return cid
        if prefer_all and len(ids) > 1:
            return None
        return ids[0] if ids else None

    def _fill_clients(self) -> None:
        clients = self.svc.db.clients()
        cb = self.client_switch
        cb.blockSignals(True)
        cb.clear()
        if len(clients) > 1:
            cb.addItem(f"All clients ({len(clients)})", ALL_CLIENTS)
        for c in clients:
            cb.addItem(c.name, c.id)
            cb.setItemData(cb.count() - 1, c.industry or c.name, Qt.ToolTipRole)
        cb.setPlaceholderText("No clients yet")
        cb.setCurrentIndex(cb.findData(ALL_CLIENTS if self.svc.client_id is None else self.svc.client_id))
        cb.setEnabled(bool(clients))
        cb.blockSignals(False)

    def _client_switched(self) -> None:
        data = self.client_switch.currentData()
        self.set_client(None if data == ALL_CLIENTS else data)

    def set_client(self, client_id: int | None) -> None:
        """Switch every page to this client (None = all clients) and remember the choice."""
        self.svc.client_id = self._valid_client(client_id, prefer_all=client_id is None)
        self.svc.db.set_setting("current_client", "all" if self.svc.client_id is None else str(self.svc.client_id))
        self.reload()

    # --- navigation -------------------------------------------------------------------

    def show_page(self, key: str) -> None:
        page = self.pages[key]
        self._current = key
        self.nav_buttons[key].setChecked(True)
        self.stack.setCurrentWidget(page)
        self.page_title.setText(page.title)
        self.page_sub.setText(page.subtitle)
        if key in self._dirty:
            self._refresh_page(key)

    def _navigate(self, key: str, filters: dict) -> None:
        page = self.pages[key]
        if hasattr(page, "apply_filters"):
            page.apply_filters({k: v for k, v in filters.items() if k != "search"})
        if page.has_search:  # opening a record: search the table for it (or clear an old search)
            page.set_search(filters.get("search", ""))
        self.show_page(key)

    # --- theme --------------------------------------------------------------------------

    def _toggle_theme(self) -> None:
        new = "light" if self.tokens is DARK else "dark"
        self.svc.db.set_setting("theme", new)
        self.pages["data"].theme.blockSignals(True)
        self.pages["data"].theme.setCurrentText(new.title())
        self.pages["data"].theme.blockSignals(False)
        self.apply_theme(new)

    def apply_theme(self, name: str, refresh: bool = True) -> None:
        self.tokens = DARK if name == "dark" else LIGHT
        app = QApplication.instance()
        apply_palette(app, self.tokens)
        app.setStyleSheet(stylesheet(self.tokens))
        self.theme_btn.setText("Light mode" if name == "dark" else "Dark mode")
        for p in self.pages.values():
            p.set_tokens(self.tokens)
        if refresh:  # charts and colour markers are drawn with the theme colours
            self._dirty = set(self.pages)
            self._refresh_page(self._current)

    def closeEvent(self, event) -> None:
        self._alert_timer.stop()
        self._sync_timer.stop()
        self._timer.stop()
        if not wait_for_background_jobs(0):
            self.show_message("Finishing an email that is being sent…")
            QApplication.setOverrideCursor(Qt.WaitCursor)
            try:
                wait_for_background_jobs(30_000)
            finally:
                QApplication.restoreOverrideCursor()
        super().closeEvent(event)
