"""Production-readiness checks: data safety, audit trail, validation, backups and UI behaviour."""
import os
import sqlite3
import threading
from datetime import date

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
QtWidgets = pytest.importorskip("PySide6.QtWidgets")

from immigration_tracker import notifications as N  # noqa: E402
from immigration_tracker import rules as R  # noqa: E402
from immigration_tracker.db import Database, DatabaseBusy, Cerpac, EQPosition  # noqa: E402
from immigration_tracker.excel_io import ImportReport, _as_date, _check_dates  # noqa: E402
from immigration_tracker.services import TrackerService  # noqa: E402

TODAY = date(2026, 11, 16)


@pytest.fixture(scope="module")
def app():
    return QtWidgets.QApplication.instance() or QtWidgets.QApplication([])


# --- data safety -------------------------------------------------------------------------

def test_locked_database_is_reported_not_replaced(tmp_path):
    path = tmp_path / "t.db"
    Database(path).close()
    holder = sqlite3.connect(path)
    holder.execute("BEGIN EXCLUSIVE")
    try:
        with pytest.raises(DatabaseBusy):
            Database(path, timeout=0.1)
    finally:
        holder.rollback()
        holder.close()
    assert path.exists() and not list(tmp_path.glob("tracker-damaged-*"))  # nothing was set aside


def test_damaged_database_is_set_aside_and_a_fresh_one_opened(tmp_path):
    path = tmp_path / "tracker.db"
    path.write_bytes(b"this is not a database" * 100)
    db = Database(path)
    assert db.recovered_from is not None and db.recovered_from.exists()
    assert db.eq_positions() == []


def test_manual_changes_are_recorded_in_activity_history(tmp_path):
    db = Database(tmp_path / "t.db")
    cid = db.add_client("Acme")
    p = EQPosition(None, 1, "ALPHA", date(2024, 1, 1), date(2024, 1, 1), client_id=cid)
    db.save_eq(p)
    other = EQPosition(None, 3, "BRAVO", date(2024, 1, 1), date(2024, 1, 1), client_id=cid)
    db.save_eq(other)
    cp = Cerpac(None, 1, "x", p.id, date(2027, 1, 1), client_id=cid)
    db.save_cerpac(cp)
    cp.expat, cp.eq_id = "New Person", other.id
    db.save_cerpac(cp)
    db.delete_cerpac([cp.id])
    db.set_fmi_approval([p.id], date(2026, 1, 1))
    gone = EQPosition(None, 2, "TO DELETE", date(2024, 1, 1), date(2024, 1, 1), client_id=cid)
    db.save_eq(gone)
    db.delete_eq([gone.id])
    uid = db.add_client_user(cid, "o@acme.com", "Ola", "Owner")
    db.update_client_user(uid, "Manager", "Ola", True)
    db.delete_client_user(uid)
    db.update_client(cid, "Acme Ltd", "Mining")
    db.archive_client(cid)
    db.unarchive_client(cid)
    log = [(r["action"], r["item_type"], r["field"], r["old_value"], r["new_value"])
           for r in reversed(db.activity_logs())]
    assert ("Added", "eq_position", None, None, None) in log
    assert ("Added", "cerpac", None, None, None) in log
    assert ("Edited", "cerpac", "expat", "x", "New Person") in log
    assert ("Edited", "cerpac", "EQ position", "ALPHA", "BRAVO") in log  # the link shows titles, not ids
    assert ("Deleted", "cerpac", None, None, None) in log
    assert ("Edited", "eq_position", "FMI approval", "01-Jan-2024", "01-Jan-2026") in log
    assert ("Deleted", "eq_position", None, None, None) in log
    assert ("Edited", "team_member", "role", "Owner", "Manager") in log
    assert ("Edited", "client", "name", "Acme", "Acme Ltd") in log
    assert [a for a, t, *_ in log if t == "client"] == ["Added", "Edited", "Edited", "Archived", "Restored"]
    # Saving without changes adds nothing.
    n = len(db.activity_logs())
    db.save_eq(db.eq_positions()[0])
    assert len(db.activity_logs()) == n
    # Search covers the action and the user columns too.
    assert db.activity_logs("Archived") and db.activity_logs(search="Restored")
    assert all(r["item_type"] in ("client", "team_member") for r in db.activity_logs(item_type="client,team_member"))


def test_daily_backup_once_and_only_with_data(tmp_path):
    db = Database(tmp_path / "t.db")
    assert db.backup_if_due() is None  # nothing to protect yet
    db.save_eq(EQPosition(None, 1, "P1", date(2024, 1, 1), date(2024, 1, 1)))
    assert db.backup_if_due() is not None
    assert db.backup_if_due() is None  # already done today
    assert len(db.backups()) == 1


def test_restore_rejects_files_that_are_not_backups(tmp_path):
    db = Database(tmp_path / "t.db")
    db.save_eq(EQPosition(None, 1, "P1", date(2024, 1, 1), date(2024, 1, 1)))
    other = tmp_path / "other.db"
    sqlite3.connect(other).execute("CREATE TABLE x(a)").connection.close()
    with pytest.raises(sqlite3.DatabaseError):
        db.restore(other)
    junk = tmp_path / "junk.db"
    junk.write_bytes(b"junk" * 500)
    with pytest.raises(sqlite3.DatabaseError):
        db.restore(junk)
    assert [p.title for p in db.eq_positions()] == ["P1"]  # untouched
    good = db.backup("manual")
    db.delete_eq([db.eq_positions()[0].id])
    db.restore(good)
    assert [p.title for p in db.eq_positions()] == ["P1"]
    assert db.activity_logs()[0]["action"] == "Restored from backup"


def test_upgrade_stops_eepnl_reminders_without_deleting_data(tmp_path):
    path = tmp_path / "t.db"
    db = Database(path)
    db.set_setting("notify_kinds", "EQ notification (7 months),EEPNL quota notification (7 months),"
                                   "EEPNL quota expiry,CERPAC expiry")
    db.conn.execute("INSERT INTO quotas(title, client_id) VALUES ('OLD QUOTA', NULL)")
    db.conn.execute("PRAGMA user_version = 7")
    db.conn.commit()
    db.close()
    db = Database(path)
    assert db.get_setting("notify_kinds").startswith("EQ notification (12 months),CERPAC expiry,TWP")
    assert db.conn.execute("SELECT title FROM quotas").fetchall()[0][0] == "OLD QUOTA"  # kept, just not used


def test_sn_taken_is_per_client_and_ignores_the_record_itself(tmp_path):
    db = Database(tmp_path / "t.db")
    a, b = db.add_client("A"), db.add_client("B")
    rid = db.save_eq(EQPosition(None, 5, "ALPHA", None, None, client_id=a))
    assert db.sn_taken("eq_positions", 5, a) == "ALPHA"
    assert db.sn_taken("eq_positions", 5, a, exclude_id=rid) is None
    assert db.sn_taken("eq_positions", 5, b) is None


def test_duplicate_team_email_is_rejected_case_insensitively(tmp_path):
    from immigration_tracker.client_manager import ClientManager
    db = Database(tmp_path / "t.db")
    cid = db.add_client("A")
    mgr = ClientManager(db)
    mgr.add_client_user(cid, "Owner@Acme.com", "", "Owner")
    with pytest.raises(ValueError, match="already a team member"):
        mgr.add_client_user(cid, "owner@acme.com", "", "Manager")


# --- import -----------------------------------------------------------------------------

@pytest.mark.parametrize("text, expected", [
    ("05/01/2026", date(2026, 1, 5)), ("2026-01-05 00:00:00", date(2026, 1, 5)), ("5 January 2026", date(2026, 1, 5)),
    ("05-Jan-26", date(2026, 1, 5)), ("  5  Jan 2026 ", date(2026, 1, 5)), ("January 5, 2026", date(2026, 1, 5)),
    ("TBD", None), ("", None),
])
def test_text_dates_are_read_day_first(text, expected):
    assert _as_date(text) == expected


def test_implausible_dates_are_flagged():
    rep = ImportReport()
    _check_dates(rep, "row 9", first_grant=date(1926, 1, 1), expiry=date(2026, 1, 1))
    assert len(rep.warnings) == 1 and "1926" in rep.warnings[0]


# --- email ---------------------------------------------------------------------------------

def test_smtp_settings_errors_are_explained(tmp_path):
    db = Database(tmp_path / "t.db")
    db.set_setting("notify_method", "smtp")
    with pytest.raises(N.DeliveryError, match="SMTP host"):
        N.send_email(db, ["a@b.com"], "s", "<p>h</p>", "t")
    db.set_setting("smtp_host", "localhost")
    db.set_setting("smtp_from", "x@y.com")
    db.set_setting("smtp_port", "abc")
    with pytest.raises(N.DeliveryError, match="port"):
        N.send_email(db, ["a@b.com"], "s", "<p>h</p>", "t")
    db.set_setting("smtp_port", "587")
    db.set_setting("smtp_user", "me")
    db.set_setting("smtp_password", "not-a-dpapi-blob")
    with pytest.raises(N.DeliveryError, match="password"):
        N.send_email(db, ["a@b.com"], "s", "<p>h</p>", "t")


# --- dialogs -------------------------------------------------------------------------------

def test_missing_required_date_is_not_filled_with_today(app):
    from immigration_tracker.ui.dialogs import EQDialog
    rec = EQPosition(1, 1, "ALPHA", None, date(2025, 1, 1))  # imported without a first grant
    dlg = EQDialog(rec, TODAY)
    assert dlg.first_grant.value() is None and not dlg.first_grant.enabled.isHidden()
    assert "first grant" in dlg.validate()
    assert dlg.fmi.enabled.isHidden()  # present required dates don't show the tick box
    dlg.first_grant.enabled.setChecked(True)
    dlg.first_grant.edit.setDate(date(2024, 1, 1))
    assert dlg.validate() is None and dlg.result_record().first_grant == date(2024, 1, 1)


def test_dialog_asks_before_saving_a_duplicate_sn_or_future_fmi(app):
    from immigration_tracker.ui.dialogs import EQDialog
    rec = EQPosition(None, 3, "ALPHA", date(2024, 1, 1), date(2025, 1, 1))
    dlg = EQDialog(rec, TODAY, sn_owner=lambda sn: "BRAVO" if sn == 3 else None)
    assert "already used by 'BRAVO'" in dlg.confirmation()
    dlg.sn.setValue(4)
    assert dlg.confirmation() is None
    dlg.fmi.edit.setDate(date(2027, 1, 1))
    assert "in the future" in dlg.confirmation()
    dlg.fmi.edit.setDate(date(2023, 1, 1))
    assert "earlier than the first grant" in dlg.validate()


def test_validation_message_is_shown_in_the_form(app):
    from immigration_tracker.ui.dialogs import EQDialog
    dlg = EQDialog(EQPosition(None, 1, "", date(2024, 1, 1), date(2025, 1, 1)), TODAY)
    dlg._on_save()
    assert not dlg.error.isHidden() and "title" in dlg.error.text() and dlg.result() == 0


# --- widgets ---------------------------------------------------------------------------------

def test_responsive_grid_reflows_by_width(app):
    from immigration_tracker.ui.widgets import ResponsiveGrid
    grid = ResponsiveGrid(min_width=200, spacing=10)
    cards = [QtWidgets.QLabel(str(i)) for i in range(6)]
    for c in cards:
        grid.add(c)
    grid._relayout(1400)
    assert {grid.grid.getItemPosition(grid.grid.indexOf(c))[0] for c in cards} == {0}
    grid._relayout(700)  # 3 per row
    assert [grid.grid.getItemPosition(grid.grid.indexOf(c))[:2] for c in cards[:4]] == [(0, 0), (0, 1), (0, 2),
                                                                                       (1, 0)]


def test_table_search_matches_any_column(app):
    from immigration_tracker.ui.widgets import Column, DataTable, RowTableModel
    model = RowTableModel([Column("A", lambda r: r[0]), Column("B", lambda r: r[1], "date")], {}, lambda: TODAY)
    table = DataTable(model, {"red": "#f00", "text_muted": "#999"})
    model.set_rows([("alpha", date(2026, 1, 5)), ("bravo", None)])
    table.proxy.set_text("05-JAN")
    assert table.proxy.rowCount() == 1
    table.proxy.set_text("")
    assert table.proxy.rowCount() == 2


def test_background_job_reports_back_on_the_ui_thread(app):
    from PySide6.QtCore import QEventLoop, QObject, QTimer
    from immigration_tracker.ui.widgets import run_in_background
    owner, loop, seen = QObject(), QEventLoop(), {}

    def done(result, error):
        seen.update(result=result, error=error, thread=threading.current_thread())
        loop.quit()
    run_in_background(owner, lambda: threading.current_thread().name, done)
    QTimer.singleShot(5000, loop.quit)
    loop.exec()
    assert seen["error"] is None and seen["result"] != threading.main_thread().name
    assert seen["thread"] is threading.main_thread()


# --- main window -----------------------------------------------------------------------------

def test_dashboard_welcome_until_there_is_data_and_lazy_refresh(app, tmp_path):
    from immigration_tracker.ui.main_window import MainWindow
    db = Database(tmp_path / "t.db")
    w = MainWindow(TrackerService(db, today=TODAY))
    dash = w.pages["dashboard"]
    assert not dash.welcome.isHidden() and dash.report.isHidden()
    assert dash.metric_grid.grid.count() == 5 and dash.chart_grid.grid.count() == 2  # visuals are laid out
    assert dash.status_grid.grid.count() == 4 and dash.group_grid.grid.count() == 4  # one per register
    db.save_eq(EQPosition(None, 1, "ALPHA", date(2024, 1, 1), date(2024, 12, 12)))
    w.reload()
    assert dash.welcome.isHidden() and not dash.report.isHidden()
    assert "eq" in w._dirty  # hidden pages wait until they are opened
    w.show_page("eq")
    assert "eq" not in w._dirty and w.pages["eq"].table.proxy.rowCount() == 1
    w.close()


def test_table_buttons_follow_the_selection(app, tmp_path):
    from immigration_tracker.ui.main_window import MainWindow
    db = Database(tmp_path / "t.db")
    db.save_eq(EQPosition(None, 1, "ALPHA", date(2024, 1, 1), date(2024, 12, 12)))
    w = MainWindow(TrackerService(db, today=TODAY))
    w.show_page("eq")
    eq = w.pages["eq"]
    assert eq._selection_buttons and not any(b.isEnabled() for b in eq._selection_buttons)
    eq.table.selectRow(0)
    assert all(b.isEnabled() for b in eq._selection_buttons)
    w.close()


def test_reminder_rules_tab_reflects_notification_settings(app, tmp_path):
    from immigration_tracker.ui.main_window import MainWindow
    db = Database(tmp_path / "t.db")
    w = MainWindow(TrackerService(db, today=TODAY))
    data = w.pages["data"]
    w._navigate("data", {"tab": "Reminder rules"})
    assert data.tabs.tabText(data.tabs.currentIndex()) == "Reminder rules"
    rows = data.rules_model.rows
    assert len(rows) == len(N.ALERT_KINDS) + 3 and {r[5] for r in rows} == {"Off"}  # alerts are off by default
    db.set_setting("notify_enabled", "1")
    w.reload()
    status = {r[1]: r[5] for r in data.rules_model.rows}
    assert status[R.EV_EQ_NOTIFY] == "On" and status[R.EV_HEADS_UP] == "Off" and status["Escalation to Manager"] == "On"
    w.close()


def test_archived_client_can_be_restored(app, tmp_path, monkeypatch):
    from immigration_tracker.ui.main_window import MainWindow
    db = Database(tmp_path / "t.db")
    cid = db.add_client("Acme")
    db.archive_client(cid)
    w = MainWindow(TrackerService(db, today=TODAY))
    data = w.pages["data"]
    assert not data.archived_btn.isHidden()
    monkeypatch.setattr(QtWidgets.QInputDialog, "getItem", staticmethod(lambda *a, **k: (a[3][0], True)))
    data._restore_client()
    assert [c.name for c in db.clients()] == ["Acme"] and w.svc.client_id == cid
    w.close()
