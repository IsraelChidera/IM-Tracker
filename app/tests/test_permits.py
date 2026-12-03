"""Temporary Work Permits and business visas: rules, reminders, import/export, pages; EQ day-before expiry."""
import os
from datetime import date, timedelta

import openpyxl
import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from immigration_tracker import notifications as N  # noqa: E402
from immigration_tracker import rules as R  # noqa: E402
from immigration_tracker.db import Database, EQPosition, Permit  # noqa: E402
from immigration_tracker.excel_io import export_workbook, import_workbook  # noqa: E402
from immigration_tracker.reimport import apply_import, plan_import  # noqa: E402
from immigration_tracker.services import TrackerService  # noqa: E402
from records import WORKBOOK  # noqa: E402

TODAY = date(2026, 11, 24)
D = date


def _status(t, expiry, arrival, departed=None, today=TODAY):
    return R.compute_permit(t, expiry, arrival, departed, today).status


def test_departure_and_status_progression():
    c = R.compute_permit(R.TWP, D(2027, 2, 16), D(2026, 11, 23), None, TODAY)
    assert (c.departure, c.notice, c.status) == (D(2027, 2, 21), D(2027, 1, 22), R.PT_IN_COUNTRY)
    assert c.conflict  # expires 5 days before the expected departure
    c = R.compute_permit(R.BUSINESS_VISA, D(2027, 2, 16), D(2026, 12, 7), None, TODAY)
    assert (c.departure, c.status, c.conflict) == (D(2027, 1, 6), R.PT_AWAITING, False)
    v, exp, arr = R.BUSINESS_VISA, D(2027, 2, 16), D(2026, 11, 1)  # departure 1 Dec
    assert _status(v, exp, arr, today=D(2026, 11, 16)) == R.PT_IN_COUNTRY
    assert _status(v, exp, arr, today=D(2026, 11, 17)) == R.PT_DUE
    assert _status(v, exp, arr, today=D(2026, 12, 1)) == R.PT_DUE
    assert _status(v, exp, arr, today=D(2026, 12, 2)) == R.PT_OVERSTAY
    assert _status(v, exp, arr, D(2026, 11, 30), D(2026, 12, 2)) == R.PT_DEPARTED
    assert _status(v, D(2026, 12, 31), None) == R.PT_AWAITING
    assert _status(v, D(2026, 12, 8), None) == R.PT_EXPIRING
    assert _status(v, D(2026, 11, 23), None) == R.PT_EXPIRED
    assert _status(v, D(2026, 12, 8), D(2026, 12, 20)) == R.PT_EXPIRING  # planned arrival after the expiry
    assert _status(v, None, None) == R.NOT_SET


def test_events_actions_and_reminder_emails(tmp_path):
    db = Database(tmp_path / "t.db")
    db.save_permit(R.SRC_TWP, Permit(None, 1, "Sri", D(2026, 11, 19), D(2027, 2, 16), D(2026, 11, 23)))
    db.save_permit(R.SRC_BV, Permit(None, 1, "Mark", D(2026, 10, 20), D(2027, 2, 18), D(2026, 11, 1)))
    db.save_permit(R.SRC_BV, Permit(None, 2, "Gone", D(2026, 9, 1), D(2026, 12, 1), D(2026, 9, 5), D(2026, 10, 1)))
    db.save_permit(R.SRC_BV, Permit(None, 3, "Late", D(2026, 9, 1), D(2026, 12, 1), D(2026, 10, 5)))
    db.save_permit(R.SRC_TWP, Permit(None, 2, "Blank"))
    svc = TrackerService(db, TODAY)
    assert {(a.person, a.status) for a in svc.action_items()} == {
        ("Sri", R.PT_CONFLICT), ("Mark", R.PT_DUE), ("Late", R.PT_OVERSTAY)}
    assert {e.kind for e in svc.events if e.person == "Mark"} == {
        R.BUSINESS_VISA.ev_departure_notify, R.BUSINESS_VISA.ev_departure}  # expiry is after the departure
    assert len([e for e in svc.events if e.person == "Sri"]) == 4
    assert not [e for e in svc.events if e.person in ("Gone", "Blank")]
    assert all(e.client_id for e in svc.events)
    due = N.pending_alerts(db, svc)
    assert {(a.event.person, a.event.kind, a.threshold) for a in due} == {
        ("Mark", R.BUSINESS_VISA.ev_departure_notify, 0), ("Mark", R.BUSINESS_VISA.ev_departure, 7)}
    subject, html, text = N.build_email(due, TODAY, client="X")
    assert "2 Business visa notifications" in subject and "Mark must depart in 7 days" in html
    assert "BUSINESS VISAS (2)" in text and "depart by 01 Dec 2026" in text
    tiles = {t.key: t.count for t in svc.tiles()}
    assert (tiles["visa_total"], tiles["visa_overstay"], tiles["twp_conflict"], tiles["twp_missing"]) == (3, 1, 1, 1)
    weeks = svc.departures_by_week()
    assert sum(w[1] for w in weeks) == 1 and sum(w[2] for w in weeks) == 1


def test_v10_upgrade_keeps_data_and_adds_reminders(tmp_path):
    path = tmp_path / "t.db"
    db = Database(path)
    db.save_eq(EQPosition(None, 1, "KEEP", D(2024, 1, 1), D(2025, 1, 1)))
    with db.conn:
        db.conn.execute("ALTER TABLE eq_positions DROP COLUMN day_before")
        for t in R.PERMIT_TYPES:
            db.conn.execute(f"DROP TABLE {t.table}")
        db.conn.execute("UPDATE settings SET value = 'CERPAC expiry' WHERE key = 'notify_kinds'")
        db.conn.execute("PRAGMA user_version = 9")
    db.close()
    db = Database(path)
    [p] = db.eq_positions()
    assert p.title == "KEEP" and p.day_before is False and db.permits(R.SRC_TWP) == []
    assert db.get_setting("notify_kinds").split(",") == ["CERPAC expiry", *R.PERMIT_KINDS]


def test_day_before_expiry():
    c = R.compute_eq(D(2014, 7, 15), D(2024, 7, 10), TODAY, day_before=True)
    assert (c.expiry, c.blackout_date, c.eq_notification) == (D(2026, 7, 9), D(2026, 1, 9), D(2025, 7, 9))
    # FMI approval on the 1st: the template's DAY(D-1) would give 30 Jul instead of 30 Jun.
    assert R.compute_eq(D(2024, 7, 1), D(2024, 7, 1), TODAY, day_before=True).expiry == D(2026, 6, 30)
    # One day short of the lifespan is the final term, not renewable for one more day.
    c = R.compute_eq(D(2023, 1, 5), D(2025, 1, 5), TODAY, day_before=True)
    assert (c.renewable, c.lifecycle) == (R.NOT_RENEWABLE, R.LC_FINAL_TERM)


def _plan(db, rep):
    return plan_import(db.eq_positions(), rep.positions, db.cerpacs(), rep.cerpacs,
                       {s: db.permits(s) for s in rep.permits}, rep.permits)


@pytest.mark.skipif(not WORKBOOK.exists(), reason="source workbook not present")
def test_workbook_import_matches_excel_and_round_trips(tmp_path):
    rep = import_workbook(str(WORKBOOK))
    assert {s: len(v) for s, v in rep.permits.items()} == {R.SRC_TWP: 4, R.SRC_BV: 4}
    assert sum(bool(p.day_before) for p in rep.positions) == 6  # rows 51-56
    wb = openpyxl.load_workbook(WORKBOOK, data_only=True)
    for t, sheet in ((R.TWP, "TWP"), (R.BUSINESS_VISA, "Business Visa")):
        for row, p in zip(range(3, 7), rep.permits[t.source]):
            shown = wb[sheet][f"F{row}"].value
            assert R.compute_permit(t, p.expiry, p.arrival, None, TODAY).departure == (shown.date() if shown else None)
    db = Database(tmp_path / "t.db")
    apply_import(db, _plan(db, rep), False, "book.xlsx")
    assert not _plan(db, import_workbook(str(WORKBOOK))).has_changes
    out = tmp_path / "out.xlsx"
    export_workbook(str(out), db.eq_positions(), db.cerpacs(), permits={s: db.permits(s) for s in R.PERMITS})
    again = import_workbook(str(out))  # not yet calculated by Excel: day-before is read from the formula
    assert [p.day_before for p in again.positions] == [p.day_before for p in rep.positions]
    assert not _plan(db, again).has_changes


def test_reimport_updates_renews_keeps_and_replaces(tmp_path):
    def book(rows, visa=True):
        wb = openpyxl.Workbook()
        wb.active.append(["S/N", "EQ POSITION TITLE", "FIRST GRANT", "MOST RECENT FMI APPROVAL"])
        wb.active.append([1, "ENGINEER", D(2024, 1, 1), D(2025, 1, 1)])
        if visa:
            ws = wb.create_sheet("Business Visa")
            ws.append(["S/N", "Name of expat", "Issue Date", "Expiry date", "Arrival date"])
            for r in rows:
                ws.append(r)
        wb.save(tmp_path / "b.xlsx")
        return import_workbook(str(tmp_path / "b.xlsx"))
    db = Database(tmp_path / "t.db")
    apply_import(db, _plan(db, book([[1, "Jane", D(2026, 1, 1), D(2026, 4, 1), D(2026, 1, 5)],
                                     [2, "Bob", None, None, None]])), False)
    ids = {p.expat: p.id for p in db.permits(R.SRC_BV)}
    db.set_departed(R.SRC_BV, [ids["Jane"]], D(2026, 2, 1))
    # Same document with blank cells: nothing is erased. Bob's dates arrive. A file without the sheet changes nothing.
    n = apply_import(db, _plan(db, book([[1, "Jane", D(2026, 1, 1), None, None],
                                         [2, "Bob", D(2026, 5, 1), D(2026, 8, 1), None]])), False)
    by = {p.expat: p for p in db.permits(R.SRC_BV)}
    assert (by["Jane"].arrival, by["Jane"].departed, by["Bob"].expiry) == (D(2026, 1, 5), D(2026, 2, 1), D(2026, 8, 1))
    assert (by["Bob"].id, n[R.SRC_BV]["Updated"]) == (ids["Bob"], 1)
    assert R.SRC_BV not in _plan(db, book([], visa=False)).permits
    # A new issue date is a new visa: the old arrival and departure must not carry over.
    apply_import(db, _plan(db, book([[1, "JANE", D(2026, 9, 1), D(2026, 12, 1), None]])), False)
    by = {p.expat.upper(): p for p in db.permits(R.SRC_BV)}
    assert (by["JANE"].arrival, by["JANE"].departed, by["JANE"].expiry) == (None, None, D(2026, 12, 1)) and "BOB" in by
    apply_import(db, _plan(db, book([[1, "JANE", D(2026, 9, 1), D(2026, 12, 1), None]])), True)
    assert [p.expat for p in db.permits(R.SRC_BV)] == ["JANE"]
    assert any(r["item_type"] == "visa" and r["action"] == "Removed by import" for r in db.activity_logs())


QtWidgets = pytest.importorskip("PySide6.QtWidgets")


@pytest.fixture(scope="module")
def app():
    return QtWidgets.QApplication.instance() or QtWidgets.QApplication([])


def test_pages_dashboard_and_drill_through(app, tmp_path):
    from immigration_tracker.ui.main_window import MainWindow
    db = Database(tmp_path / "t.db")
    for src, t in R.PERMITS.items():
        for i, (exp, arr, dep) in enumerate((
                (D(2027, 2, 16), D(2026, 11, 23), None), (D(2026, 12, 1), None, None), (D(2026, 11, 1), None, None),
                (D(2027, 2, 1), TODAY - timedelta(days=t.stay_days + 3), None), (D(2027, 6, 1), D(2026, 12, 20), None),
                (D(2027, 2, 1), D(2026, 11, 1), D(2026, 11, 20)), (None, None, None),
                (D(2027, 6, 1), TODAY - timedelta(days=t.stay_days - 3), None)), 1):
            db.save_permit(src, Permit(None, i, f"P{i}", D(2026, 8, 1), exp, arr, dep))
    w = MainWindow(TrackerService(db, today=TODAY))
    dash = w.pages["dashboard"]
    for t in w.svc.tiles():
        dash._open_tile(t.key)
        assert w.stack.currentWidget().table.proxy.rowCount() == t.count, t.key
    for src in R.PERMITS:
        dash.set_type(src)
        assert not dash.permit_cards[src].isHidden() and not dash.dep_card.isHidden() and dash.pie_card.isHidden()
        t = R.PERMITS[src]
        assert not dash.metrics["in_country"].isHidden() and dash.metrics["in_country"].value.text() == "3"
        assert "EQ" not in dash.report_sub.text() and "CERPAC" not in dash.report_sub.text()
        labels = [s.label() for s in dash.type_view.chart().series()[0].slices()]
        assert labels and not any(x.startswith(("EQ", "CERPAC")) for x in labels)
        assert dash.actions_table.isColumnHidden(3) and dash.ms_table.isColumnHidden(5)
        dash._open_metric("in_country")
        assert w.stack.currentWidget().table.proxy.rowCount() == 3 and w.stack.currentWidget() is w.pages[t.page]
        dash._open_metric("due")
        ms = w.pages["alerts"].table.proxy
        assert ms.rowCount() and {w.pages["alerts"].model.rows[ms.mapToSource(ms.index(i, 0)).row()].source
                                  for i in range(ms.rowCount())} == {src}
        for metric in ("expired", "health"):
            dash._open_metric(metric)
            page = w.stack.currentWidget()
            assert page is w.pages[R.PAGE_OF[src]]
            shown = page.table.proxy.rowCount()
            value = dash.metrics[metric]
            assert str(shown) == (value.value.text() if metric == "expired" else value.hint.text().split()[0])
    dash.set_type(R.SRC_EQ)
    assert dash.dep_card.isHidden() and dash.metrics["in_country"].isHidden()  # no Vacant card
    assert not dash.actions_table.isColumnHidden(3)
    page = w.pages["visa"]
    w.show_page("visa")
    page.apply_filters({"departing": 7})
    assert page.table.proxy.rowCount() == 1
    alerts = w.pages["alerts"]
    w.show_page("alerts")
    alerts.apply_filters({"type": R.SRC_BV, "state": ""})
    alerts.table.selectRow(0)
    alerts.edit()
    assert w.stack.currentWidget() is page and page.table.proxy.rowCount() == 1
    w.close()


def test_dialogs_validate(app):
    from immigration_tracker.ui.dialogs import DepartureDialog, EQDialog, PermitDialog
    dlg = PermitDialog(R.TWP, Permit(None, 1, "", client_id=1), TODAY)
    assert "name" in dlg.validate()
    dlg.expat.setText(" Sri  V ")
    assert dlg.validate() is None and dlg.confirmation() is None
    dlg.expiry.set_value(D(2027, 2, 16))
    dlg.arrival.set_value(D(2026, 11, 23))
    assert "after the expiry" in dlg.confirmation()
    dlg.departed.set_value(D(2026, 11, 1))
    assert "earlier than the arrival" in dlg.validate()
    dlg.departed.set_value(TODAY + timedelta(days=2))
    assert "future" in dlg.validate()
    dlg.departed.set_value(None)
    assert (dlg.result_record().expat, dlg.result_record().arrival) == ("Sri V", D(2026, 11, 23))
    assert "No arrival" in DepartureDialog([Permit(1, 1, "X")], TODAY).validate()
    eq = EQDialog(EQPosition(1, 1, "A", D(2024, 7, 10), D(2024, 7, 10), day_before=True), TODAY)
    assert eq.result_record().day_before is True and "09-Jul-2026" in eq.preview.text()


def test_dashboard_cards_default_and_preferences(app, tmp_path):
    """All / EQ / CERPAC views: every card but Expired by default (Vacant included), chosen in Preferences.
    TWP / business visa views keep their own set with In country."""
    from immigration_tracker.ui.main_window import MainWindow
    from records import add_eq
    db = Database(tmp_path / "t.db")
    add_eq(db, 1, "ENGINEER", D(2024, 1, 1), D(2025, 12, 1), "Jane", D(2027, 1, 1))
    add_eq(db, 2, "ADVISOR", D(2024, 1, 1), D(2025, 12, 1))
    db.save_permit(R.SRC_TWP, Permit(None, 1, "P1", D(2026, 10, 1), D(2027, 6, 1), D(2026, 11, 1)))
    w = MainWindow(TrackerService(db, today=TODAY))
    dash = w.pages["dashboard"]

    def shown():
        return [k for k, c in dash.metrics.items() if not c.isHidden()]

    for view in ("", R.SRC_EQ, R.SRC_CERPAC):
        dash.set_type(view)
        assert shown() == ["records", "actions", "due", "vacant", "health"], view
    assert dash.metrics["vacant"].value.text() == "1"
    dash._open_metric("vacant")
    assert w.stack.currentWidget() is w.pages["eq"] and w.pages["eq"].table.proxy.rowCount() == 1
    for src in R.PERMITS:
        dash.set_type(src)
        assert shown() == ["records", "actions", "expired", "due", "in_country", "health"]

    data = w.pages["data"]
    data.card_boxes["expired"].setChecked(True)
    data.card_boxes["vacant"].setChecked(False)
    assert db.get_setting("dashboard_cards") == "records,actions,expired,due,health"
    dash.set_type(R.SRC_EQ)
    assert shown() == ["records", "actions", "expired", "due", "health"]
    for key in ("records", "actions", "expired", "due"):
        data.card_boxes[key].setChecked(False)
    data.card_boxes["health"].setChecked(False)  # the last one can't be unticked
    assert data.card_boxes["health"].isChecked() and db.get_setting("dashboard_cards") == "health"
