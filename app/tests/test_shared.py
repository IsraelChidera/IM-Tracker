"""Shared tracker: one Excel workbook in a shared OneDrive folder is the client's single source of truth."""
import os
from datetime import date

import openpyxl
import pytest

from immigration_tracker import rules as R
from immigration_tracker import shared as S
from immigration_tracker.db import (STATUS_DONE, STATUS_IN_PROGRESS, STATUS_NOT_STARTED, Cerpac, Database,
                                    EQPosition, Permit)
from immigration_tracker.excel_io import EQ_HEADER_ROW, EQ_SHEET, OTHER_CERPACS_SHEET
from immigration_tracker.notifications import matter_key
from immigration_tracker.services import TrackerService

TODAY = date(2026, 11, 26)
D = date


@pytest.fixture
def setup(tmp_path):
    db = Database(tmp_path / "tracker.db")
    cid = db.add_client("Acme")
    p1 = db.save_eq(EQPosition(None, 1, "Drilling Manager", D(2022, 3, 1), D(2026, 3, 1), "eq note", client_id=cid))
    p2 = db.save_eq(EQPosition(None, 2, "Logistics Lead", D(2023, 5, 10), D(2025, 5, 10), client_id=cid))
    db.save_eq(EQPosition(None, 3, "Vacant Role", D(2024, 1, 1), D(2026, 1, 1), client_id=cid))
    db.save_cerpac(Cerpac(None, 1, "John Smith", p1, D(2027, 6, 30), "cp note", client_id=cid))
    db.save_cerpac(Cerpac(None, 2, "Ana Lee", p2, D(2027, 1, 31), client_id=cid))
    db.save_cerpac(Cerpac(None, 4, "Second Holder", p2, D(2027, 9, 1), client_id=cid))
    db.save_cerpac(Cerpac(None, 5, "No Position", None, D(2027, 3, 15), client_id=cid))
    for i, name in enumerate(["Ravi Kumar", "Mei Chen"], start=1):
        db.save_permit(R.SRC_TWP, Permit(None, i, name, D(2026, 10, 1), D(2027, 4, 1), D(2026, 11, 1), client_id=cid))
    db.save_permit(R.SRC_BV, Permit(None, 1, "Olu Ade", D(2026, 11, 1), D(2027, 2, 1), D(2026, 11, 20),
                                    notes="visa note", client_id=cid))
    path = tmp_path / "OneDrive - Org" / "Shared" / "Acme tracker.xlsx"
    path.parent.mkdir(parents=True)
    return db, cid, path


def _snapshot(db, cid):
    return (sorted((p.sn, p.title, p.first_grant, p.fmi_approval, p.notes, bool(p.day_before))
                   for p in db.eq_positions(cid)),
            sorted((c.expat, c.cerpac_expiry, c.notes, c.eq_id is not None) for c in db.cerpacs(cid)),
            {s: sorted((p.expat, p.approval_date, p.expiry, p.arrival, p.departed, p.notes)
                       for p in db.permits(s, cid)) for s in R.PERMITS})


def _events(db, cid, source, who):
    return [e for e in TrackerService(db, TODAY, cid).events if e.source == source and who in (e.person, e.position)]


def _edit(path, sheet, header_text, edits):
    """edits: {(row match text, column header): value}. Rows found by any cell equal to the match text."""
    wb = openpyxl.load_workbook(path)
    ws = wb[sheet]
    head = next(r for r in ws.iter_rows(max_row=10) if any(str(c.value or "").startswith(header_text) for c in r))
    cols = {str(c.value).split("\n")[0].strip().upper(): c.column for c in head if c.value}
    for (match, col), value in edits.items():
        if match is None:  # first blank row
            row = next(r for r in range(head[0].row + 1, ws.max_row + 1) if ws.cell(r, 2).value in (None, ""))
        else:
            row = next(r for r in range(head[0].row + 1, ws.max_row + 1)
                       if any(ws.cell(r, c).value == match for c in range(1, 4)))
        ws.cell(row, cols[col.upper()]).value = value
    wb.save(path)


def test_create_writes_shared_layout_and_round_trips(setup):
    db, cid, path = setup
    m = matter_key(_events(db, cid, R.SRC_CERPAC, "Ana Lee")[0])
    db.set_matter_status(m, STATUS_IN_PROGRESS)
    before = _snapshot(db, cid)
    S.create(db, cid, path, TODAY)
    assert S.shared_path(db, cid) == path.resolve() and S.is_sender(db, cid)
    assert S.sender_of(path) == S.computer_name()

    wb = openpyxl.load_workbook(path)
    assert wb.sheetnames == [EQ_SHEET, OTHER_CERPACS_SHEET, "TWP", "Business Visa"]
    ws = wb[EQ_SHEET]
    assert ws.protection.sheet and not ws["B8"].protection.locked and ws[f"B{EQ_HEADER_ROW}"].protection.locked
    assert [ws.cell(EQ_HEADER_ROW, c).value for c in (19, 20, 21)] == ["CERPAC NOTES", "EQ ACTION STATUS",
                                                                        "CERPAC ACTION STATUS"]
    other = [r[1] for r in wb[OTHER_CERPACS_SHEET].iter_rows(min_row=5, values_only=True) if r[1]]
    assert other == ["No Position", "Second Holder"]

    res = S.sync_client(db, cid, force=True, today=TODAY)
    assert not res.error and not res.held
    assert _snapshot(db, cid) == before  # nothing lost or changed by the round trip
    assert db.matter_statuses()[m] == STATUS_IN_PROGRESS
    assert not S.sync_client(db, cid, today=TODAY).changed  # unchanged file: not read again


def test_edits_in_excel_are_mirrored(setup):
    db, cid, path = setup
    S.create(db, cid, path, TODAY)
    S.sync_client(db, cid, force=True, today=TODAY)
    _edit(path, EQ_SHEET, "S/N", {("Drilling Manager", "CERPAC EXPIRY"): D(2027, 8, 31),
                                  ("Drilling Manager", "NOTES"): None,
                                  ("Drilling Manager", "EQ ACTION STATUS"): "done"})
    _edit(path, "TWP", "S/N", {("Mei Chen", "Name of expat"): None})
    _edit(path, "Business Visa", "S/N", {(None, "Name of expat"): "New Visitor",
                                         (None, "Issue date"): D(2026, 11, 20)})
    res = S.sync_client(db, cid, today=TODAY)
    assert res.changed and not res.error, res
    john = next(c for c in db.cerpacs(cid) if c.expat == "John Smith")
    assert john.cerpac_expiry == D(2027, 8, 31)
    assert next(p for p in db.eq_positions(cid) if p.sn == 1).notes == ""  # a cleared cell clears the app too
    assert [p.expat for p in db.permits(R.SRC_TWP, cid)] == ["Ravi Kumar"]
    assert sorted(p.expat for p in db.permits(R.SRC_BV, cid)) == ["New Visitor", "Olu Ade"]
    statuses = db.matter_statuses()
    assert all(statuses.get(matter_key(e)) == STATUS_DONE for e in _events(db, cid, R.SRC_EQ, "Drilling Manager"))


def test_old_status_is_not_carried_to_a_renewed_expiry(setup):
    db, cid, path = setup
    S.create(db, cid, path, TODAY)
    _edit(path, "TWP", "S/N", {("Ravi Kumar", "ACTION STATUS"): "Done"})
    S.sync_client(db, cid, today=TODAY)
    old = {matter_key(e) for e in _events(db, cid, R.SRC_TWP, "Ravi Kumar")}
    assert all(db.matter_statuses().get(m) == STATUS_DONE for m in old)

    _edit(path, "TWP", "S/N", {("Ravi Kumar", "Arrival date"): D(2026, 12, 15)})  # new stay; status left on Done
    S.sync_client(db, cid, today=TODAY)
    new = {matter_key(e) for e in _events(db, cid, R.SRC_TWP, "Ravi Kumar")} - old
    assert new and all(db.matter_statuses().get(m, STATUS_NOT_STARTED) == STATUS_NOT_STARTED for m in new)
    assert any("Ravi Kumar" in w and "old expiry" in w for w in S.status(db, cid).warnings)

    _edit(path, "TWP", "S/N", {("Ravi Kumar", "ACTION STATUS"): "Not started"})
    S.sync_client(db, cid, today=TODAY)
    _edit(path, "TWP", "S/N", {("Ravi Kumar", "ACTION STATUS"): "In progress"})
    S.sync_client(db, cid, today=TODAY)
    assert all(db.matter_statuses().get(m) == STATUS_IN_PROGRESS for m in new)


def test_large_removal_is_held_until_confirmed(setup):
    db, cid, path = setup
    S.create(db, cid, path, TODAY)
    S.sync_client(db, cid, force=True, today=TODAY)
    before = _snapshot(db, cid)
    wb = openpyxl.load_workbook(path)
    for name in (EQ_SHEET, OTHER_CERPACS_SHEET):
        ws = wb[name]
        for r in range(1, ws.max_row + 1):
            ws.cell(r, 2).value = None if r > (EQ_HEADER_ROW if name == EQ_SHEET else 4) else ws.cell(r, 2).value
    wb.save(path)
    res = S.sync_client(db, cid, today=TODAY)
    assert res.held and _snapshot(db, cid) == before
    assert S.status(db, cid).held
    res = S.sync_client(db, cid, confirm_removal=True, today=TODAY)
    assert res.changed and not db.eq_positions(cid) and not S.status(db, cid).held


def test_only_the_sender_laptop_sends(setup, monkeypatch):
    db, cid, path = setup
    other = db.add_client("Not shared")
    assert S.may_send(db, other)
    S.create(db, cid, path, TODAY)
    assert S.may_send(db, cid)
    monkeypatch.setenv("COMPUTERNAME", "ANOTHER-LAPTOP")
    assert not S.may_send(db, cid) and S.may_send(db, other)
    S.claim_sender(path)
    assert S.may_send(db, cid) and S.sender_of(path) == "ANOTHER-LAPTOP"


def test_missing_file_keeps_last_data(setup):
    db, cid, path = setup
    S.create(db, cid, path, TODAY)
    S.sync_client(db, cid, force=True, today=TODAY)
    before = _snapshot(db, cid)
    os.replace(path, path.with_suffix(".moved"))
    res = S.sync_client(db, cid, today=TODAY)
    assert "can't be found" in res.error and _snapshot(db, cid) == before
    S.unlink(db, cid)
    assert not S.is_shared(db, cid)


QtWidgets = pytest.importorskip("PySide6.QtWidgets")


@pytest.fixture(scope="module")
def app():
    return QtWidgets.QApplication.instance() or QtWidgets.QApplication([])


def test_app_is_read_only_for_a_shared_client(app, setup, monkeypatch):
    from immigration_tracker.ui.main_window import MainWindow
    db, cid, path = setup
    S.create(db, cid, path, TODAY)
    S.sync_client(db, cid, force=True, today=TODAY)
    shown = []
    monkeypatch.setattr(QtWidgets.QMessageBox, "exec", lambda self: shown.append(self.windowTitle()) or 0)
    w = MainWindow(TrackerService(db, today=TODAY))
    w.set_client(cid)
    before = _snapshot(db, cid)
    for key in ("eq", "cerpac", "twp", "visa"):
        page = w.pages[key]
        w.show_page(key)
        assert not page.shared_note.isHidden() and "Shared tracker" in page.shared_text.text()
        page.table.selectRow(0)
        page.add()
        page.edit()
        page.delete()
    w.show_page("alerts")
    w.pages["alerts"].table.selectRow(0)
    w.pages["alerts"]._set_status(STATUS_DONE)
    assert shown == ["Change this in the shared tracker"] * 13 and _snapshot(db, cid) == before
    assert db.matter_statuses() == {}

    w.show_page("data")
    data = w.pages["data"]
    assert "uses the shared tracker" in data.shared_state.text() and "this laptop" in data.shared_state.text()
    assert data.shared_buttons["create"].isHidden() and not data.shared_buttons["open"].isHidden()
    data.import_excel()
    assert shown[-1] == "Change this in the shared tracker"

    other = db.add_client("Local only")
    w.set_client(other)
    w.show_page("eq")
    assert w.pages["eq"].shared_note.isHidden()
    w.show_page("data")
    assert not data.shared_buttons["create"].isHidden() and data.shared_buttons["open"].isHidden()
