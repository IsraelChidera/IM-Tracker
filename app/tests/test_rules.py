from datetime import date, datetime

import openpyxl
import pytest

from immigration_tracker import rules as R
from immigration_tracker.db import Database
from immigration_tracker.excel_io import export_workbook, import_workbook
from immigration_tracker.services import TrackerService
from records import WORKBOOK, add_eq

# Date on which Excel last recalculated the cached values in the workbook.
CACHE_TODAY = date(2026, 11, 24)


def test_excel_date_rolls_over_like_excel():
    assert R.add_months(date(2027, 10, 30), -8) == date(2027, 3, 2)
    assert R.add_months(date(2027, 3, 31), -1) == date(2027, 3, 3)
    assert R.add_years(date(2024, 2, 29), 2) == date(2026, 3, 1)


def test_edate_clamps():
    assert R.edate(date(2026, 8, 31), 6) == date(2027, 2, 28)
    assert R.edate(date(2013, 3, 8), 72) == date(2019, 3, 8)


def test_datedif_months():
    assert R.datedif_months(date(2026, 1, 31), date(2026, 2, 28)) == 0
    assert R.datedif_months(date(2026, 10, 15), date(2027, 9, 11)) == 10
    assert R.datedif_months(date(2027, 1, 1), date(2026, 1, 1)) is None


def test_row_sn5_matches_spec():
    c = R.compute_eq(date(2025, 10, 30), date(2025, 10, 30), CACHE_TODAY, expat="Expat 5")
    assert c.expiry == date(2027, 10, 30)
    assert c.validity == date(2029, 10, 30)
    assert c.renewable == R.RENEWABLE
    assert c.blackout_date == date(2027, 4, 30)
    assert c.eq_notification == date(2026, 10, 30)  # 12 months before EQ expiry
    assert c.lead_to_blackout == date(2027, 3, 2)
    assert R.compute_cerpac(date(2027, 6, 28), CACHE_TODAY).notification == date(2027, 2, 28)


def test_blank_inputs_do_not_crash():
    c = R.compute_eq(None, None, CACHE_TODAY)
    assert c.expiry is None and c.vacant
    cp = R.compute_cerpac(None, CACHE_TODAY)
    assert cp.notification is None and cp.status == R.CERPAC_MISSING


def test_status_progression():
    fg, fmi = date(2025, 1, 1), date(2025, 1, 1)  # expiry 2027-01-01
    assert R.compute_eq(fg, fmi, date(2025, 12, 31)).status == R.ST_OK
    assert R.compute_eq(fg, fmi, date(2026, 1, 1)).status == R.ST_NOTIFY      # 12 months before
    assert R.compute_eq(fg, fmi, date(2026, 4, 30)).status == R.ST_NOTIFY
    assert R.compute_eq(fg, fmi, date(2026, 5, 2)).status == R.ST_HEADS_UP    # 8 months: 2 months before blackout
    assert R.compute_eq(fg, fmi, date(2026, 6, 2)).status == R.ST_HEADS_UP
    assert R.compute_eq(fg, fmi, date(2026, 7, 2)).status == R.ST_BLACKOUT
    assert R.compute_eq(fg, fmi, date(2027, 1, 2)).status == R.ST_EXPIRED


def _d(v):
    return v.date() if isinstance(v, datetime) else v


@pytest.mark.skipif(not WORKBOOK.exists(), reason="source workbook not present")
def test_matches_excel_cached_values():
    ws = openpyxl.load_workbook(WORKBOOK, data_only=True)["EQ & CERPAC Tracker"]
    checked = 0
    for r in range(8, ws.max_row + 1):
        if not ws[f"B{r}"].value or not isinstance(ws[f"D{r}"].value, datetime):
            continue
        c = R.compute_eq(_d(ws[f"C{r}"].value), _d(ws[f"D{r}"].value), CACHE_TODAY, expat=ws[f"N{r}"].value,
                         day_before=r >= 51)  # rows 51-56 use DAY(D-1)
        cp = R.compute_cerpac(_d(ws[f"O{r}"].value) if isinstance(ws[f"O{r}"].value, datetime) else None,
                              CACHE_TODAY)
        assert c.expiry == _d(ws[f"E{r}"].value), r
        if isinstance(ws[f"F{r}"].value, datetime):  # 'TBD' for pending NCDMB approvals
            assert c.validity_ncdmb == _d(ws[f"F{r}"].value), r
        assert c.validity == _d(ws[f"G{r}"].value), r
        assert c.renewable == ws[f"H{r}"].value, r
        assert c.blackout == ws[f"I{r}"].value, r
        assert c.blackout_date == _d(ws[f"J{r}"].value), r
        if isinstance(ws[f"K{r}"].value, int):
            assert c.shelf_life_months == ws[f"K{r}"].value, r
        # The client's template notifies 7 months before expiry; the app now notifies 12 months before (v1.7.0).
        assert c.eq_notification == R.add_months(_d(ws[f"L{r}"].value), -5), r
        assert c.lead_to_blackout == _d(ws[f"M{r}"].value), r
        if isinstance(ws[f"P{r}"].value, datetime):
            assert cp.notification == _d(ws[f"P{r}"].value), r
        checked += 1
    assert checked == 49


@pytest.mark.skipif(not WORKBOOK.exists(), reason="source workbook not present")
def test_import_roundtrip(tmp_path):
    rep = import_workbook(str(WORKBOOK))  # the workbook's EEPNL QUOTAS sheet is ignored
    assert len(rep.positions) >= 30 and rep.sheet == "EQ & CERPAC Tracker"
    db = Database(tmp_path / "t.db")
    db.replace_all(rep.positions, cerpacs=rep.cerpacs)
    svc = TrackerService(db, today=CACHE_TODAY)
    assert len(svc.eq_rows) == len(rep.positions) and len(svc.cerpac_rows) == len(rep.cerpacs)
    assert all(r.eq is not None for r in svc.cerpac_rows)  # every CERPAC sits on its row's EQ position
    assert sum(r.calc.vacant for r in svc.eq_rows) == len(rep.positions) - len(rep.cerpacs)
    out = tmp_path / "export.xlsx"
    export_workbook(str(out), db.eq_positions(), db.cerpacs())
    again = import_workbook(str(out))
    assert len(again.positions) == len(rep.positions) and len(again.cerpacs) == len(rep.cerpacs)

def test_meeting_example_eq_dates():
    # FMI approval 12 Dec 2026 -> EQ expiry 12 Dec 2028; notice 12 months before, blackout 6 months before.
    c = R.compute_eq(date(2024, 12, 12), date(2026, 12, 12), date(2026, 12, 13))
    assert c.expiry == date(2028, 12, 12)
    assert c.eq_notification == date(2027, 12, 12)
    assert c.blackout_date == date(2028, 6, 12)
    assert c.status == R.ST_OK
    assert c.lifecycle == R.LC_FINAL_TERM  # expiry reaches first grant + 4 years


def test_cerpac_notices_at_4_and_1_month():
    exp = date(2027, 3, 27)
    c = R.compute_cerpac(exp, date(2026, 11, 26))
    assert (c.notification, c.final_notification) == (date(2026, 11, 27), date(2027, 2, 27))
    assert c.status == R.CERPAC_VALID
    assert R.cerpac_status(exp, date(2026, 11, 27)) == R.CERPAC_NOTIFY
    assert R.cerpac_status(exp, date(2027, 2, 27)) == R.CERPAC_FINAL_NOTIFY
    assert R.cerpac_status(exp, exp) == R.CERPAC_FINAL_NOTIFY
    assert R.cerpac_status(exp, date(2027, 3, 28)) == R.CERPAC_EXPIRED


def test_eq_lifecycle_separates_final_term_from_expired():
    fg, today = date(2024, 1, 1), date(2026, 6, 1)  # lifespan (4 yrs) ends 2028-01-01
    # FMI approval + 2 years = EQ expiry
    assert R.compute_eq(fg, date(2025, 6, 1), today).lifecycle == R.LC_RENEWABLE
    active_final = R.compute_eq(fg, date(2026, 1, 1), today)  # expires 2028-01-01 = lifespan end
    assert active_final.lifecycle == R.LC_FINAL_TERM and active_final.status != R.ST_EXPIRED
    assert R.compute_eq(fg, date(2024, 1, 1), today).lifecycle == R.LC_EXPIRED_RENEWABLE
    # Expired after the lifespan has run out: cannot be renewed.
    assert R.compute_eq(fg, date(2024, 1, 1), date(2028, 2, 1)).lifecycle == R.LC_EXPIRED_FINAL


def test_eq_and_cerpac_actions_stay_separate(tmp_path):
    from immigration_tracker.db import EQPosition
    db = Database(tmp_path / "t.db")
    today = date(2026, 11, 16)
    add_eq(db, 1, "A", date(2016, 10, 10), date(2024, 10, 9), "x", date(2027, 5, 2))  # EQ expired
    add_eq(db, 2, "B", date(2024, 12, 12), date(2026, 12, 12), "y", date(2026, 10, 1))  # CERPAC expired
    svc = TrackerService(db, today=today)
    tiles = {t.key: t.count for t in svc.tiles()}
    assert tiles["eq_expired"] == 1 and tiles["cerpac_expired"] == 1
    assert {t.group for t in svc.tiles()} == {"eq", "cerpac", "twp", "visa"}
    assert {(a.source, a.position) for a in svc.action_items()} == {("EQ", "A"), ("CERPAC", "B")}
    assert {e.source for e in svc.events} == {R.SRC_EQ, R.SRC_CERPAC}


def test_lifespan_setting_changes_eq_lifespan_end(tmp_path):
    from immigration_tracker.db import EQPosition
    db = Database(tmp_path / "t.db")
    db.save_eq(EQPosition(None, 1, "A", date(2024, 12, 12), date(2024, 12, 12)))
    assert TrackerService(db, today=CACHE_TODAY).eq_rows[0].calc.validity == date(2028, 12, 12)
    db.set_setting("quota_lifespan_years", "6")
    assert TrackerService(db, today=CACHE_TODAY).eq_rows[0].calc.validity == date(2030, 12, 12)
