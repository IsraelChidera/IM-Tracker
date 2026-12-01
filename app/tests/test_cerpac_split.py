"""EQ positions and CERPACs are separate registers (own table, own page), linked by the position an expat holds."""
import os
import sqlite3
from datetime import date

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from immigration_tracker import rules as R  # noqa: E402
from immigration_tracker.db import SCHEMA_VERSION, Cerpac, Database  # noqa: E402
from immigration_tracker.services import TrackerService  # noqa: E402
from records import add_eq  # noqa: E402

TODAY = date(2026, 11, 16)


def test_v9_upgrade_moves_expats_into_their_own_cerpac_table(tmp_path):
    path = tmp_path / "v8.db"
    db = Database(path)
    cid = db.default_client_id()
    db.close()
    # A v8 file: expat and CERPAC expiry stored on the EQ position, no cerpacs table.
    c = sqlite3.connect(path)
    with c:
        c.execute("DROP TABLE cerpacs")
        for sn, title, expat, exp in ((1, "ENGINEER", "Jane Doe", "2027-03-01"), (2, "ADVISOR", "Vacant", None),
                                      (3, "MANAGER", "", None), (4, "LEAD", "", "2027-05-01")):
            c.execute("INSERT INTO eq_positions(sn, title, first_grant, fmi_approval, expat, cerpac_expiry, client_id) "
                      "VALUES (?, ?, '2025-01-01', '2025-01-01', ?, ?, ?)", (sn, title, expat, exp, cid))
        c.execute("PRAGMA user_version = 8")
    c.close()

    db = Database(path)
    assert db.conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    ids = {p.title: p.id for p in db.eq_positions()}
    got = sorted((cp.sn, cp.expat, cp.eq_id, cp.cerpac_expiry, cp.client_id) for cp in db.cerpacs())
    assert got == [(1, "Jane Doe", ids["ENGINEER"], date(2027, 3, 1), cid),
                   (4, "", ids["LEAD"], date(2027, 5, 1), cid)]  # a date without a name is kept, to be named
    svc = TrackerService(db, TODAY)
    assert {r.rec.title for r in svc.eq_rows if r.calc.vacant} == {"ADVISOR", "MANAGER"}
    assert any(r["action"] == "Upgraded" for r in db.activity_logs())


def test_cerpacs_have_their_own_milestones_and_survive_eq_deletion(tmp_path):
    db = Database(tmp_path / "t.db")
    pid = add_eq(db, 1, "ENGINEER", date(2024, 1, 1), date(2024, 12, 1), "Jane", date(2026, 12, 1))
    svc = TrackerService(db, TODAY)
    [eq], [cp] = svc.eq_rows, svc.cerpac_rows
    assert eq.expat == "Jane" and not eq.calc.vacant and cp.position == "ENGINEER" and cp.eq is eq
    cerpac_events = [e for e in svc.events if e.source == R.SRC_CERPAC]
    assert {e.record_id for e in cerpac_events} == {cp.rec.id} and {e.position for e in cerpac_events} == {"ENGINEER"}
    item = next(a for a in svc.action_items() if a.source == R.SRC_CERPAC)
    assert (item.page, item.search, item.status) == ("cerpac", "Jane", R.CERPAC_FINAL_NOTIFY)

    db.delete_eq([pid])
    svc = TrackerService(db, TODAY)
    assert svc.eq_rows == [] and svc.cerpac_rows[0].position == R.NO_EQ_POSITION
    assert svc.cerpac_rows[0].eq_status == R.NO_EQ_POSITION
    assert "Not linked to an EQ position" in next(a for a in svc.action_items()).next_step


def test_cerpac_warns_when_its_eq_is_in_blackout(tmp_path):
    db = Database(tmp_path / "t.db")
    add_eq(db, 1, "ENGINEER", date(2024, 1, 1), date(2025, 2, 1), "Jane", date(2026, 12, 1))  # EQ expires 2027-02-01
    svc = TrackerService(db, TODAY)
    assert svc.eq_rows[0].calc.status == R.ST_BLACKOUT
    item = next(a for a in svc.action_items() if a.source == R.SRC_CERPAC)
    assert "in blackout" in item.next_step


QtWidgets = pytest.importorskip("PySide6.QtWidgets")


@pytest.fixture(scope="module")
def app():
    return QtWidgets.QApplication.instance() or QtWidgets.QApplication([])


def test_sidebar_has_separate_eq_and_cerpac_pages(app, tmp_path):
    from immigration_tracker.ui.main_window import NAV, MainWindow
    db = Database(tmp_path / "t.db")
    add_eq(db, 1, "ENGINEER", date(2024, 1, 1), date(2024, 12, 1), "Jane", date(2026, 12, 1))
    add_eq(db, 2, "ADVISOR", date(2024, 1, 1), date(2024, 12, 1))
    w = MainWindow(TrackerService(db, today=TODAY))
    assert [(k, label) for k, label, _ in NAV][1:3] == [("eq", "EQ Positions"), ("cerpac", "CERPAC")]
    assert "notifications" not in w.pages  # moved into Data & Settings
    eq, cp = w.pages["eq"], w.pages["cerpac"]
    w.show_page("eq")
    headers = [c.header for c in eq.columns]
    assert "CERPAC expiry" in headers and "CERPAC status" not in headers  # the holder's CERPAC date, for reference
    assert eq.table.proxy.rowCount() == 2
    eq.apply_filters({"status": R.VACANT})
    assert eq.table.proxy.rowCount() == 1
    w.show_page("cerpac")
    assert cp.table.proxy.rowCount() == 1 and "EQ position" in [c.header for c in cp.columns]
    # A CERPAC milestone opens the CERPAC page, searched to the expat.
    alerts = w.pages["alerts"]
    w.show_page("alerts")
    alerts.apply_filters({"type": R.SRC_CERPAC, "state": ""})
    alerts.table.selectRow(0)
    alerts.edit()
    assert w.stack.currentWidget() is cp and cp.search.text() == "Jane" and cp.table.proxy.rowCount() == 1
    w.close()


def test_cerpac_dialog_links_a_position_and_checks_input(app):
    from immigration_tracker.ui.dialogs import CerpacDialog
    eq_a = R.compute_eq(date(2024, 1, 1), date(2024, 12, 1), TODAY)
    positions = [(10, "#1  ENGINEER", eq_a, "Bob"), (11, "#2  ADVISOR", eq_a, "")]
    dlg = CerpacDialog(Cerpac(None, 3, "", client_id=1), TODAY, positions)
    assert "name" in dlg.validate()
    dlg.expat.setText("  Jane   Doe ")
    dlg.position.setCurrentIndex(dlg.position.findData(11))
    assert dlg.validate() is None and dlg.confirmation() is None
    rec = dlg.result_record()
    assert (rec.expat, rec.eq_id, rec.client_id) == ("Jane Doe", 11, 1)
    dlg.position.setCurrentIndex(dlg.position.findData(10))
    assert "already held by Bob" in dlg.confirmation()
    dlg.position.setEditText("NOT A POSITION")
    assert "Choose an EQ position" in dlg.validate()
    dlg.position.setCurrentIndex(0)
    assert dlg.validate() is None and dlg.result_record().eq_id is None


def test_eq_filters_by_status_vacancy_year_month_and_upcoming_expiry(app, tmp_path):
    from immigration_tracker.ui.main_window import MainWindow
    db = Database(tmp_path / "t.db")
    # EQ expiry = FMI approval + 2 years
    add_eq(db, 1, "ENGINEER", date(2024, 1, 1), date(2025, 1, 10), "Jane", date(2027, 6, 1))   # 10 Jan 2027
    add_eq(db, 2, "ADVISOR", date(2024, 1, 1), date(2025, 3, 5))                              # 5 Mar 2027, vacant
    add_eq(db, 3, "MANAGER", date(2024, 1, 1), date(2026, 1, 20), "Bob", date(2026, 12, 1))   # 20 Jan 2028
    add_eq(db, 4, "LEAD", date(2020, 1, 1), date(2024, 6, 1), "Ann", date(2026, 10, 1))       # 1 Jun 2026: expired
    w = MainWindow(TrackerService(db, today=TODAY))
    w.show_page("eq")
    eq = w.pages["eq"]

    def shown():
        return sorted(eq.table.proxy.data(eq.table.proxy.index(i, 2)) for i in range(eq.table.proxy.rowCount()))

    assert eq._filter_data["year"] == ["", 2026, 2027, 2028]  # years present in the data
    eq.apply_filters({"year": 2027})
    assert shown() == ["ADVISOR", "ENGINEER"]
    eq.apply_filters({"year": 2027, "month": 1})
    assert shown() == ["ENGINEER"]
    eq.apply_filters({"month": 1})  # January of any year
    assert shown() == ["ENGINEER", "MANAGER"]
    eq.apply_filters({"expiring": 90})  # TODAY is 16 Nov 2026
    assert shown() == ["ENGINEER"]
    eq.apply_filters({"expiring": -1})
    assert shown() == ["LEAD"]
    eq.apply_filters({"status": R.VACANT})
    assert shown() == ["ADVISOR"]
    eq.apply_filters({"status": "Filled"})
    assert shown() == ["ENGINEER", "LEAD", "MANAGER"]
    eq.apply_filters({"status": R.ST_EXPIRED})
    assert shown() == ["LEAD"] and not eq.clear_btn.isHidden()
    eq.apply_filters({})
    eq.search.setText("bob")  # search by expat name …
    eq._apply_search()
    assert shown() == ["MANAGER"] and eq.count.text() == "1 of 4 EQ positions"
    eq.set_search("advis")  # … or by EQ position
    assert shown() == ["ADVISOR"]

    cp = w.pages["cerpac"]
    w.show_page("cerpac")
    cp.apply_filters({"year": 2026, "expiring": 30})  # CERPAC expiry 1 Dec 2026
    assert cp.table.proxy.rowCount() == 1
    w.close()


def test_notifications_are_a_settings_tab(app, tmp_path):
    from immigration_tracker.ui.main_window import MainWindow
    db = Database(tmp_path / "t.db")
    w = MainWindow(TrackerService(db, today=TODAY))
    assert "Notifications" not in [b.text() for b in w.nav_buttons.values()]
    w._navigate("data", {"tab": "Notifications"})
    data = w.pages["data"]
    assert data.tabs.currentWidget() is data.notifications and w.stack.currentWidget() is data
    data.notifications.open_clients.emit()  # "Manage team…" goes to the Clients tab
    assert data.tabs.tabText(data.tabs.currentIndex()) == "Clients"
    w.close()
