"""Import from / export to the Excel tracker workbook: the 'EQ & CERPAC Tracker', 'TWP' and 'Business Visa' sheets.

The TWP and Business Visa sheets are optional; a register whose sheet is missing is left untouched. EQ positions and
CERPACs sit on one sheet: columns A-M describe the EQ
position and the EXPAT / CERPAC EXPIRY columns the expat holding it. On import each row becomes an EQ position and,
unless it is vacant, a CERPAC linked to it. Other sheets (such as the client's "EEPNL QUOTAS" register) are ignored.
Export writes the same combined sheet (so the file stays live in Excel) plus a separate CERPAC sheet.

Shared tracker (export with shared=True): the workbook everyone edits in a shared OneDrive folder. It adds Action status
columns (Not started / In progress / Done), a CERPAC NOTES column, an 'Other CERPACs' sheet (expats without an EQ
position, or a second expat on a position) instead of the read-only CERPAC sheet, blank rows ready for new records,
dropdowns, date checks and sheet protection on the header rows (no password).
"""
from __future__ import annotations

import zipfile
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

import openpyxl
from openpyxl.formatting.rule import CellIsRule, FormulaRule
from openpyxl.styles import Alignment, Border, Font, PatternFill, Protection, Side
from openpyxl.worksheet.datavalidation import DataValidation
from openpyxl.worksheet.protection import SheetProtection
from openpyxl.utils import get_column_letter
from openpyxl.utils.datetime import from_excel
from openpyxl.utils.exceptions import InvalidFileException

from . import rules as R
from .db import ACTION_STATUSES, Cerpac, EQPosition, Permit

EQ_SHEET = "EQ & CERPAC Tracker"
CERPAC_SHEET = "CERPAC"
OTHER_CERPACS_SHEET = "Other CERPACs"


@dataclass
class ImportReport:
    positions: list[EQPosition] = field(default_factory=list)
    # Each CERPAC with the index in `positions` of the EQ position its expat holds.
    cerpacs: list[tuple[int | None, Cerpac]] = field(default_factory=list)
    permits: dict[str, list[Permit]] = field(default_factory=dict)  # source -> records; only sheets in the file
    warnings: list[str] = field(default_factory=list)
    sheet: str = ""
    actions: dict[str, str] = field(default_factory=dict)  # record_key -> Action status typed in the file
    cerpac_notes: bool = False  # the file has a CERPAC NOTES column (shared tracker)

    def cerpac_of(self, index: int) -> Cerpac | None:
        """The CERPAC on row `index` of positions (None = vacant)."""
        return next((c for i, c in self.cerpacs if i == index), None)


class ImportFailed(Exception):
    """User-facing import error; the message is shown as-is."""


# Day-first, as used in Nigeria/UK workbooks. Typed text dates are tried in this order.
_DATE_FORMATS = ("%d/%m/%Y", "%d-%m-%Y", "%Y-%m-%d", "%Y-%m-%d %H:%M:%S", "%d-%b-%Y", "%d %b %Y", "%d-%b-%y",
                 "%d %b %y", "%d.%m.%Y", "%d/%m/%y", "%d %B %Y", "%d-%B-%Y", "%B %d, %Y", "%b %d, %Y")
_PLAUSIBLE = (date(1980, 1, 1), date(2100, 12, 31))


def _as_date(v) -> date | None:
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    if isinstance(v, (int, float)) and not isinstance(v, bool) and 20000 < v < 80000:  # unformatted serial date
        try:
            return from_excel(v).date()
        except (ValueError, OverflowError):
            return None
    if isinstance(v, str):
        s = " ".join(v.split()).rstrip(".")
        for fmt in _DATE_FORMATS:
            try:
                return datetime.strptime(s, fmt).date()
            except ValueError:
                continue
    return None


def _check_dates(rep: ImportReport, where: str, **dates: date | None) -> None:
    """Warn about dates that are probably typing mistakes (e.g. 1926 instead of 2026)."""
    for label, d in dates.items():
        if d is not None and not (_PLAUSIBLE[0] <= d <= _PLAUSIBLE[1]):
            rep.warnings.append(f"{where}: {label.replace('_', ' ')} {d:%d-%b-%Y} looks wrong; please check it")


def record_key(source: str, rec) -> str:
    """How a record is recognised between the shared workbook and the app (for its Action status)."""
    if source == R.SRC_EQ:
        return f"EQ|{rec.sn if rec.sn is not None else ''}|{_norm(rec.title)}"
    if source == R.SRC_CERPAC:
        return f"CERPAC|{_norm(rec.expat)}"
    return f"{source}|{_norm(rec.expat)}|{rec.approval_date.isoformat() if rec.approval_date else ''}"


def _action(v, rep: "ImportReport", where: str) -> str:
    """An Action status cell: one of ACTION_STATUSES, or "" when blank or not recognised (= Not started)."""
    text = _text(v)
    if not text:
        return ""
    for status in ACTION_STATUSES:
        if text.upper() == status.upper():
            return status
    rep.warnings.append(f"{where}: Action status '{text}' is not Not started, In progress or Done; "
                        "it is treated as Not started")
    return ""


def _sn(v) -> int | None:
    if isinstance(v, bool):
        return None
    if isinstance(v, int):
        return v
    if isinstance(v, float) and v.is_integer():
        return int(v)
    if isinstance(v, str) and v.strip().isdigit():
        return int(v.strip())
    return None


def _text(v) -> str:
    return " ".join(str(v).split()) if v is not None else ""


def _norm(v) -> str:
    return _text(v).upper()


# Header matchers: (field, predicate on normalised header text). First match wins.
_EQ_COLUMNS = [
    ("sn", lambda h: h == "S/N"),
    ("title", lambda h: "EQ POSITION TITLE" in h),
    ("first_grant", lambda h: h.startswith("FIRST GRANT")),
    ("fmi", lambda h: "MOST RECENT FMI" in h),
    ("expiry", lambda h: h == "EXPIRY" or h.startswith("EQ EXPIRY")),
    ("expat", lambda h: h == "EXPAT"),
    ("cerpac", lambda h: h == "CERPAC EXPIRY"),
    ("notes", lambda h: h == "NOTES"),  # written by export_workbook
    ("cerpac_notes", lambda h: h == "CERPAC NOTES"),  # shared tracker
    ("eq_action", lambda h: h == "EQ ACTION STATUS"),
    ("cerpac_action", lambda h: h == "CERPAC ACTION STATUS"),
]
_EQ_REQUIRED = {"title": "EQ POSITION TITLE", "first_grant": "FIRST GRANT", "fmi": "MOST RECENT FMI APPROVAL"}


def _find_table(wb, title_marker: str, columns) -> tuple[str, int, dict[str, int]] | None:
    """Locate the sheet/header row containing `title_marker` and map known headers to column numbers."""
    for ws in wb.worksheets:
        for row in ws.iter_rows(min_row=1, max_row=min(ws.max_row, 40)):
            if not any(title_marker in _norm(c.value) for c in row):
                continue
            mapping: dict[str, int] = {}
            for c in row:
                h = _norm(c.value)
                for name, match in columns:
                    if name not in mapping and h and match(h):
                        mapping[name] = c.column
                        break
            return ws.title, row[0].row, mapping
    return None


def _open(path: str):
    try:
        return openpyxl.load_workbook(path, data_only=True)  # cached values of formula cells
    except FileNotFoundError as exc:
        raise ImportFailed("The file could not be found. It may have been moved or renamed.") from exc
    except PermissionError as exc:
        raise ImportFailed("The file is open or locked by another program. Close it in Excel and try "
                           "again.") from exc
    except (InvalidFileException, zipfile.BadZipFile) as exc:
        raise ImportFailed("This file can't be read. Save it as an Excel Workbook (.xlsx) without a password "
                           "and try again.") from exc
    except Exception as exc:  # openpyxl raises a wide range of parsing errors for damaged files
        raise ImportFailed(f"The workbook appears to be damaged or uses unsupported content ({exc}).") from exc


def import_workbook(path: str, allow_empty: bool = False) -> ImportReport:
    wb = _open(path)
    eq = _find_table(wb, "EQ POSITION TITLE", _EQ_COLUMNS)
    if eq is None:
        raise ImportFailed(
            "This doesn't look like an Expatriate Quota & CERPAC tracker: no 'EQ POSITION TITLE' column was found "
            "in any sheet. Your current data has not been changed.")
    sheet, header_row, cols = eq
    missing = [h for k, h in _EQ_REQUIRED.items() if k not in cols]
    if missing:
        raise ImportFailed(f"The EQ & CERPAC sheet '{sheet}' is missing required column(s): "
                           f"{', '.join(missing)}. Your current data has not been changed.")
    rep = ImportReport(sheet=sheet)
    # Formulas are only needed for EQ expiry cells that Excel has not calculated yet (e.g. a fresh app export).
    rep.cerpac_notes = "cerpac_notes" in cols
    _read_positions(wb[sheet], header_row, cols, rep, lambda: openpyxl.load_workbook(path)[sheet])
    _read_other_cerpacs(wb, rep)
    _read_permits(wb, rep)
    if not rep.positions and not allow_empty:
        raise ImportFailed("The EQ & CERPAC columns were found but no rows contain a position title. "
                           "Your current data has not been changed.")
    return rep


def _val(ws, row: int, cols: dict[str, int], name: str):
    col = cols.get(name)
    return ws.cell(row=row, column=col).value if col else None


def _day_before(p: EQPosition, cell, formula, where: str, rep: ImportReport) -> bool | None:
    """Whether the file's EQ expiry is the day before FMI approval + 2 years (None: the file doesn't say)."""
    normal = R.add_years(p.fmi_approval, R.EQ_VALIDITY_YEARS)
    expiry = _as_date(cell)
    if normal is None:
        return None
    if expiry is None:
        text = formula().replace(" ", "")
        return text.endswith(("-1)", "-1))", "-1")) if text.startswith("=") else None
    if expiry == normal:
        return False
    if expiry == normal - timedelta(days=1):
        return True
    rep.warnings.append(f"{where}: EQ expiry {expiry:%d-%b-%Y} in the file differs from FMI approval + 2 years "
                        f"({normal:%d-%b-%Y}); the app uses {normal:%d-%b-%Y}")
    return None


def _read_positions(ws, header_row: int, cols: dict[str, int], rep: ImportReport, load_formulas) -> None:
    name = ws.title
    formulas: list = []

    def expiry_formula(row: int) -> str:
        if "expiry" not in cols:
            return ""
        if not formulas:
            formulas.append(load_formulas())
        return str(formulas[0].cell(row=row, column=cols["expiry"]).value or "")

    for r in range(header_row + 1, ws.max_row + 1):
        title = _text(_val(ws, r, cols, "title"))
        if not title:
            continue
        sn = _sn(_val(ws, r, cols, "sn"))
        p = EQPosition(
            id=None, sn=sn, title=title,
            first_grant=_as_date(_val(ws, r, cols, "first_grant")),
            fmi_approval=_as_date(_val(ws, r, cols, "fmi")),
            notes=_text(_val(ws, r, cols, "notes")),
        )
        p.day_before = _day_before(p, _val(ws, r, cols, "expiry"), lambda: expiry_formula(r),
                                   f"{name} row {r} ({title})", rep)
        expat = _text(_val(ws, r, cols, "expat"))
        expat = "" if R.is_vacant(expat) else expat
        cerpac_expiry = _as_date(_val(ws, r, cols, "cerpac"))
        if p.first_grant is None or p.fmi_approval is None:
            rep.warnings.append(f"{name} row {r} ({title}): missing or unreadable first grant / FMI approval date")
        _check_dates(rep, f"{name} row {r} ({title})", first_grant=p.first_grant, FMI_approval=p.fmi_approval,
                     CERPAC_expiry=cerpac_expiry)
        if p.first_grant and p.fmi_approval and p.fmi_approval < p.first_grant:
            rep.warnings.append(f"{name} row {r} ({title}): FMI approval is earlier than the first grant")
        if expat and cerpac_expiry is None:
            rep.warnings.append(f"{name} row {r} ({expat}): no CERPAC expiry date")
        if cerpac_expiry and not expat:
            rep.warnings.append(f"{name} row {r} ({title}): CERPAC expiry without an expat name")
        where = f"{name} row {r} ({title})"
        if a := _action(_val(ws, r, cols, "eq_action"), rep, where):
            rep.actions[record_key(R.SRC_EQ, p)] = a
        if expat or cerpac_expiry:
            cp = Cerpac(None, sn, expat, cerpac_expiry=cerpac_expiry, notes=_text(_val(ws, r, cols, "cerpac_notes")))
            rep.cerpacs.append((len(rep.positions), cp))
            if a := _action(_val(ws, r, cols, "cerpac_action"), rep, where):
                rep.actions[record_key(R.SRC_CERPAC, cp)] = a
        rep.positions.append(p)


class _OneSheet:
    """Lets _find_table search a single sheet."""

    def __init__(self, ws):
        self.worksheets = [ws]


_OTHER_COLUMNS = [
    ("sn", lambda h: h == "S/N"),
    ("expat", lambda h: h == "EXPAT"),
    ("position", lambda h: h == "EQ POSITION"),
    ("cerpac", lambda h: h == "CERPAC EXPIRY"),
    ("notes", lambda h: h in ("NOTES", "CERPAC NOTES")),
    ("action", lambda h: h in ("ACTION STATUS", "CERPAC ACTION STATUS")),
]


def _read_other_cerpacs(wb, rep: ImportReport) -> None:
    """Shared tracker: CERPACs that are not on the EQ & CERPAC sheet. An EQ POSITION matching one position title links
    the CERPAC to it."""
    if OTHER_CERPACS_SHEET not in wb.sheetnames:
        return
    ws = wb[OTHER_CERPACS_SHEET]
    found = _find_table(_OneSheet(ws), "CERPAC EXPIRY", _OTHER_COLUMNS)
    if found is None or "expat" not in found[2]:
        return
    _, header_row, cols = found
    titles: dict[str, list[int]] = {}
    for i, p in enumerate(rep.positions):
        titles.setdefault(_norm(p.title), []).append(i)
    for r in range(header_row + 1, ws.max_row + 1):
        expat = _text(_val(ws, r, cols, "expat"))
        if not expat:
            continue
        where = f"{OTHER_CERPACS_SHEET} row {r} ({expat})"
        shown = _text(_val(ws, r, cols, "position"))
        index = None
        if shown and _norm(shown) != _norm(R.NO_EQ_POSITION):
            hits = titles.get(_norm(shown), [])
            if len(hits) == 1:
                index = hits[0]
            else:
                rep.warnings.append(f"{where}: EQ position '{shown}' "
                                    + ("matches several positions" if hits else "is not on the EQ & CERPAC sheet")
                                    + "; the CERPAC is kept without an EQ position")
        cp = Cerpac(None, _sn(_val(ws, r, cols, "sn")), expat, cerpac_expiry=_as_date(_val(ws, r, cols, "cerpac")),
                    notes=_text(_val(ws, r, cols, "notes")))
        if cp.cerpac_expiry is None:
            rep.warnings.append(f"{where}: no CERPAC expiry date")
        _check_dates(rep, where, CERPAC_expiry=cp.cerpac_expiry)
        rep.cerpacs.append((index, cp))
        if a := _action(_val(ws, r, cols, "action"), rep, where):
            rep.actions[record_key(R.SRC_CERPAC, cp)] = a


_PERMIT_COLUMNS = [
    ("sn", lambda h: h == "S/N"),
    ("expat", lambda h: h == "NAME OF EXPAT"),
    ("approval_date", lambda h: h in ("APPROVAL DATE", "ISSUE DATE")),
    ("expiry", lambda h: h == "EXPIRY DATE"),
    ("arrival", lambda h: h == "ARRIVAL DATE"),
    ("departure", lambda h: h.startswith("EXPECTED DEPARTURE")),
    ("departed", lambda h: h == "ACTUAL DEPARTURE"),  # written by export_workbook
    ("notes", lambda h: h == "NOTES"),
    ("action", lambda h: h == "ACTION STATUS"),
]


def _permit_type(sheet: str, headers: set[str]) -> R.PermitType | None:
    name = _norm(sheet)
    if "TWP" in name or "WORK PERMIT" in name:
        return R.TWP
    if "VISA" in name:
        return R.BUSINESS_VISA
    return R.TWP if "APPROVAL DATE" in headers else R.BUSINESS_VISA if "ISSUE DATE" in headers else None


def _read_permits(wb, rep: ImportReport) -> None:
    """TWP and Business Visa sheets: recognised by their 'Name of expat' and 'Arrival date' columns."""
    for ws in wb.worksheets:
        for row in ws.iter_rows(min_row=1, max_row=min(ws.max_row, 40)):
            headers = {_norm(c.value): c.column for c in row if c.value is not None}
            if "NAME OF EXPAT" in headers and "ARRIVAL DATE" in headers:
                break
        else:
            continue
        ptype = _permit_type(ws.title, set(headers))
        if ptype is None or ptype.source in rep.permits:
            continue
        cols: dict[str, int] = {}
        for h, column in headers.items():
            for key, match in _PERMIT_COLUMNS:
                if key not in cols and match(h):
                    cols[key] = column
                    break
        rep.permits[ptype.source] = out = []
        for r in range(row[0].row + 1, ws.max_row + 1):
            name = _text(_val(ws, r, cols, "expat"))
            if not name:
                continue
            p = Permit(None, _sn(_val(ws, r, cols, "sn")), name, notes=_text(_val(ws, r, cols, "notes")),
                       **{k: _as_date(_val(ws, r, cols, k)) for k in ("approval_date", "expiry", "arrival", "departed")})
            out.append(p)
            _check_permit(rep, ptype, p, f"{ws.title} row {r} ({name})")
            if a := _action(_val(ws, r, cols, "action"), rep, f"{ws.title} row {r} ({name})"):
                rep.actions[record_key(ptype.source, p)] = a
            shown = _as_date(_val(ws, r, cols, "departure"))
            calc = p.arrival and p.arrival + timedelta(days=ptype.stay_days)
            if shown and calc and shown != calc:
                rep.warnings.append(f"{ws.title} row {r} ({name}): expected departure {shown:%d-%b-%Y} in the file differs "
                                    f"from arrival + {ptype.stay_days} days ({calc:%d-%b-%Y}); the app uses {calc:%d-%b-%Y}")


def _check_permit(rep: ImportReport, t: R.PermitType, p: Permit, where: str) -> None:
    _check_dates(rep, where, approval_date=p.approval_date, expiry_date=p.expiry, arrival_date=p.arrival,
                 actual_departure=p.departed)
    missing = [label for label, v in ((t.approval_label.lower(), p.approval_date), ("expiry date", p.expiry),
                                      ("arrival date", p.arrival)) if v is None]
    if missing:
        rep.warnings.append(f"{where}: no {', '.join(missing)}")
    if p.approval_date and p.expiry and p.expiry < p.approval_date:
        rep.warnings.append(f"{where}: the expiry is earlier than the {t.approval_label.lower()}")
    if p.approval_date and p.arrival and p.arrival < p.approval_date:
        rep.warnings.append(f"{where}: the arrival is earlier than the {t.approval_label.lower()}")
    if p.expiry and p.arrival:
        if p.arrival > p.expiry:
            rep.warnings.append(f"{where}: the arrival is later than the expiry")
        elif (dep := p.arrival + timedelta(days=t.stay_days)) > p.expiry:
            rep.warnings.append(f"{where}: the expected departure {dep:%d-%b-%Y} is after the expiry "
                                f"{p.expiry:%d-%b-%Y}; please confirm the permitted stay")


# --- Export -----------------------------------------------------------------

_HEADER_FILL = PatternFill("solid", fgColor="1F3A5F")
_HEADER_FONT = Font(bold=True, color="FFFFFF")
_THIN = Side(style="thin", color="D0D5DD")
_BORDER = Border(left=_THIN, right=_THIN, top=_THIN, bottom=_THIN)
_RED = Font(color="C00000")
_DATE_FMT = "DD-MMM-YYYY"


def eq_headers(lifespan_years: int = R.DEFAULT_LIFESPAN_YEARS) -> list[str]:
    return [
        "S/N", "EQ  POSITION TITLE", "FIRST GRANT ", "MOST RECENT FMI APPROVAL", "EQ EXPIRY\n(FMI approval + 2 years)",
        "VALIDITY  FROM FIRST GRANT - NCDMB", "VALIDITY  FROM FIRST GRANT ",
        f"RENEWABLE - FMI\n({lifespan_years} years from first grant)",
        "BLACK OUT:  OPEN/CLOSED\n(EQ NOT AVAILABLE FOR NEW EXPAT OR CERPAC RENEWAL 6 MONTHS TO EXPIRY - DIGITAL PLATFORM  RESTRICTION)",
        "SYSTEM BLACKOUT DATE\n(6 months to EQ expiry)", "REMAINING SHELF LIFE \n(MONTHS)\n*including renewal",
        "EQ NOTIFICATION\n(12 months to EQ expiry)", "LEAD TIME TO BLACKOUT \n(2 months heads up to Blackout)",
        "EXPAT", "CERPAC EXPIRY", "CERPAC NOTIFICATION #1\n(4 months to expiry)",
        "CERPAC NOTIFICATION #2\n(1 month to expiry)", "NOTES",
    ]


EQ_HEADERS = eq_headers()
EQ_HEADER_ROW = 7


def _style_header_cell(c) -> None:
    c.fill, c.font, c.border = _HEADER_FILL, _HEADER_FONT, _BORDER
    c.alignment = Alignment(wrap_text=True, vertical="center", horizontal="center")


SPARE_ROWS = 200  # shared tracker: blank rows with formulas, ready for new records
SHARED_EQ_EXTRA = ["CERPAC NOTES", "EQ ACTION STATUS", "CERPAC ACTION STATUS"]
_ACTION_HEADER = "ACTION STATUS"
_SERIAL_1980, _SERIAL_2100 = ((d - date(1899, 12, 30)).days for d in _PLAUSIBLE)


def _eq_formulas(i: int, n: int, day_before: bool) -> list[str]:
    """Columns E-M of the EQ & CERPAC sheet for row i."""
    return [
        # "-1" outside DATE(): the template's DAY(D-1) jumps to the wrong date when D is the 1st of a month.
        f"=IF(D{i}=\"\",\"\",DATE(YEAR(D{i})+2, MONTH(D{i}), DAY(D{i})){'-1' if day_before else ''})",
        f"=IF(C{i}=\"\",\"\",DATE(YEAR(C{i})+{n}, MONTH(C{i}), DAY(C{i})))",
        f"=IF(C{i}=\"\",\"\",DATE(YEAR(C{i})+{n}, MONTH(C{i}), DAY(C{i})))",
        f"=IF(OR(E{i}=\"\",G{i}=\"\"),\"\",IF(E{i}{'+1' if day_before else ''}<G{i}, \"Renewable\", \"Not Renewable\"))",
        f"=IF(E{i}=\"\",\"\",IF(E{i}<=EDATE(TODAY(),6),\"Closed\",\"Open\"))",
        f"=IF(E{i}=\"\",\"\",DATE(YEAR(E{i}), MONTH(E{i})-6, DAY(E{i})))",
        f"=IF(E{i}=\"\",\"\",IFERROR(IF(H{i}=\"Not Renewable\", DATEDIF(TODAY(), E{i}, \"M\"), "
        f"DATEDIF(TODAY(),G{i},\"M\")),\"Expired\"))",
        f"=IF(E{i}=\"\",\"\",DATE(YEAR(E{i}), MONTH(E{i})-{R.EQ_NOTIFY_MONTHS}, DAY(E{i})))",
        f"=IF(E{i}=\"\",\"\",DATE(YEAR(E{i}), MONTH(E{i})-8, DAY(E{i})))",
    ]


def _cerpac_formulas(i: int) -> list[str]:
    """Columns P-Q of the EQ & CERPAC sheet for row i."""
    return [f"=IF(O{i}=\"\",\"\",DATE(YEAR(O{i}), MONTH(O{i})-4, DAY(O{i})))",
            f"=IF(O{i}=\"\",\"\",DATE(YEAR(O{i}), MONTH(O{i})-1, DAY(O{i})))"]


def export_workbook(path: str, positions: list[EQPosition], cerpacs: list[Cerpac] = (),
                    lifespan_years: int = R.DEFAULT_LIFESPAN_YEARS,
                    permits: dict[str, list[Permit]] | None = None, shared: bool = False,
                    actions: dict[str, str] | None = None) -> None:
    """Writes inputs + the original Excel formulas in the original layout so the file stays live in Excel.
    The EXPAT / CERPAC EXPIRY columns show the CERPAC linked to each position; every CERPAC (including any not
    linked to a position) is also listed on the CERPAC sheet.
    shared=True writes the shared tracker layout (see the module docstring); `actions` gives each record's Action
    status by record_key."""
    n = lifespan_years
    actions = actions or {}
    holders: dict[int, list[Cerpac]] = {}
    ids = {p.id for p in positions}
    for c in cerpacs:
        if c.eq_id is not None and c.eq_id in ids:
            holders.setdefault(c.eq_id, []).append(c)
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = EQ_SHEET
    ws["B2"] = "Expatriate Quota & CERPAC Tracker"
    ws["B2"].font = Font(bold=True, size=14)
    headers = eq_headers(n) + (SHARED_EQ_EXTRA if shared else [])
    for col, h in enumerate(headers, start=1):
        _style_header_cell(ws.cell(row=EQ_HEADER_ROW, column=col, value=h))
    ws.row_dimensions[EQ_HEADER_ROW].height = 90
    others: list[Cerpac] = [c for c in cerpacs if c.eq_id not in ids or c.eq_id is None] if shared else []
    date_cols = (3, 4, 5, 6, 7, 10, 12, 13, 15, 16, 17)
    for i, p in enumerate(positions, start=EQ_HEADER_ROW + 1):
        held = holders.get(p.id, [])
        if shared:  # one expat per row; any second expat on the position goes to the Other CERPACs sheet
            others += held[1:]
            held = held[:1]
        expat = " / ".join(c.expat for c in held if c.expat)
        cerpac_expiry = min((c.cerpac_expiry for c in held if c.cerpac_expiry), default=None)
        values = [p.sn, p.title, p.first_grant, p.fmi_approval, *_eq_formulas(i, n, bool(p.day_before)),
                  expat or "Vacant", cerpac_expiry, *_cerpac_formulas(i), p.notes or None]
        if shared:
            cp = held[0] if held else None
            values += [(cp.notes or None) if cp else None, actions.get(record_key(R.SRC_EQ, p)),
                       actions.get(record_key(R.SRC_CERPAC, cp)) if cp else None]
        for col, v in enumerate(values, start=1):
            c = ws.cell(row=i, column=col, value=v)
            c.border = _BORDER
            if col in date_cols:
                c.number_format = _DATE_FMT
    first = EQ_HEADER_ROW + 1
    last = max(first, EQ_HEADER_ROW + len(positions))
    if shared:  # blank rows ready for new positions: typing the dates fills in the formula columns
        for i in range(EQ_HEADER_ROW + len(positions) + 1, EQ_HEADER_ROW + len(positions) + SPARE_ROWS + 1):
            for col, v in [*zip(range(5, 14), _eq_formulas(i, n, False)), *zip((16, 17), _cerpac_formulas(i))]:
                ws.cell(row=i, column=col, value=v)
            for col in range(1, len(headers) + 1):
                c = ws.cell(row=i, column=col)
                c.border = _BORDER
                if col in date_cols:
                    c.number_format = _DATE_FMT
        last = EQ_HEADER_ROW + len(positions) + SPARE_ROWS
    ws.conditional_formatting.add(f"H{first}:H{last}", CellIsRule(operator="equal", formula=['"Not Renewable"'], font=_RED))
    ws.conditional_formatting.add(f"I{first}:I{last}", CellIsRule(operator="equal", formula=['"Closed"'], font=_RED))
    ws.conditional_formatting.add(f"N{first}:N{last}", CellIsRule(operator="equal", formula=['"Vacant"'], font=_RED))
    for a, b in (("J", "J"), ("L", "M"), ("O", "Q")):
        ws.conditional_formatting.add(
            f"{a}{first}:{b}{last}", FormulaRule(formula=[f"AND({a}{first}<>\"\",{a}{first}<TODAY())"], font=_RED))
    widths = [6, 42, 14, 14, 14, 14, 14, 16, 18, 14, 12, 14, 14, 20, 14, 14, 14, 30] + [30, 16, 16] * shared
    for idx, w in enumerate(widths, start=1):
        ws.column_dimensions[get_column_letter(idx)].width = w
    ws.freeze_panes = f"C{first}"
    if shared:
        _make_shared(ws, EQ_HEADER_ROW, len(headers), last, dates="CDO", actions="TU")
        _other_cerpacs_sheet(wb, positions, others, actions)
    else:
        _cerpac_sheet(wb, positions, cerpacs)
    for t in R.PERMIT_TYPES:
        _permit_sheet(wb, t, (permits or {}).get(t.source, []), shared, actions)
    wb.save(path)


def _make_shared(ws, header: int, ncols: int, last: int, dates: str, actions: str) -> None:
    """Shared tracker sheet: Action status dropdowns, date checks, an Excel filter on the header row, and protection
    that locks only the rows down to the header (no password: Review → Unprotect Sheet removes it)."""
    first = header + 1
    dv = DataValidation(type="list", formula1='"' + ",".join(ACTION_STATUSES) + '"', allow_blank=True,
                        showErrorMessage=True, errorTitle="Action status",
                        error="Choose Not started, In progress or Done (or leave it blank).")
    for c in actions:
        dv.add(f"{c}{first}:{c}{last}")
    ws.add_data_validation(dv)
    dd = DataValidation(type="date", operator="between", formula1=str(_SERIAL_1980), formula2=str(_SERIAL_2100),
                        allow_blank=True, showErrorMessage=True, errorTitle="Date",
                        error="Type a date, for example 15/03/2027.")
    for c in dates:
        dd.add(f"{c}{first}:{c}{last}")
    ws.add_data_validation(dd)
    for row in ws.iter_rows(min_row=first, max_row=last, max_col=ncols):
        for c in row:
            c.protection = Protection(locked=False)
    ws.auto_filter.ref = f"A{header}:{get_column_letter(ncols)}{last}"
    # True = not allowed. Editing, adding and deleting rows, sorting, filtering and formatting stay allowed;
    # renaming, moving or deleting columns (which would break the link with the app) is not.
    ws.protection = SheetProtection(sheet=True, formatCells=False, formatColumns=False, formatRows=False,
                                    insertRows=False, deleteRows=False, sort=False, autoFilter=False,
                                    insertColumns=True, deleteColumns=True, selectLockedCells=False,
                                    selectUnlockedCells=False)


OTHER_CERPACS_HEADERS = ["S/N", "EXPAT", "EQ POSITION", "CERPAC EXPIRY", "CERPAC NOTIFICATION #1\n(4 months to expiry)",
                         "CERPAC NOTIFICATION #2\n(1 month to expiry)", "CERPAC NOTES", "CERPAC ACTION STATUS"]


def _other_cerpacs_sheet(wb, positions: list[EQPosition], cerpacs: list[Cerpac], actions: dict[str, str]) -> None:
    """Shared tracker: CERPACs not shown on the EQ & CERPAC sheet (no EQ position, or a second expat on one)."""
    titles = {p.id: p.title for p in positions}
    ws = wb.create_sheet(OTHER_CERPACS_SHEET)
    ws["B1"] = "CERPACs not on the EQ & CERPAC sheet"
    ws["B1"].font = Font(bold=True, size=14)
    ws["B2"] = ("Expats without an EQ position, or a second expat on a position. Type the EQ position title exactly as "
                "on the EQ & CERPAC sheet to link it, or leave it blank.")
    ws["B2"].font = Font(italic=True, color="667085")
    header = 4
    for col, h in enumerate(OTHER_CERPACS_HEADERS, start=1):
        _style_header_cell(ws.cell(row=header, column=col, value=h))
    ws.row_dimensions[header].height = 45
    last = header + len(cerpacs) + SPARE_ROWS
    for i in range(header + 1, last + 1):
        c = cerpacs[i - header - 1] if i - header - 1 < len(cerpacs) else None
        values = [c.sn, c.expat, titles.get(c.eq_id) or None, c.cerpac_expiry] if c else [None] * 4
        values += [f"=IF(D{i}=\"\",\"\",DATE(YEAR(D{i}), MONTH(D{i})-4, DAY(D{i})))",
                   f"=IF(D{i}=\"\",\"\",DATE(YEAR(D{i}), MONTH(D{i})-1, DAY(D{i})))"]
        values += [c.notes or None, actions.get(record_key(R.SRC_CERPAC, c))] if c else [None, None]
        for col, v in enumerate(values, start=1):
            cell = ws.cell(row=i, column=col, value=v)
            cell.border = _BORDER
            if col in (4, 5, 6):
                cell.number_format = _DATE_FMT
    first = header + 1
    ws.conditional_formatting.add(
        f"D{first}:F{last}", FormulaRule(formula=[f"AND(D{first}<>\"\",D{first}<TODAY())"], font=_RED))
    for idx, w in enumerate([6, 32, 42, 14, 16, 16, 30, 16], start=1):
        ws.column_dimensions[get_column_letter(idx)].width = w
    ws.freeze_panes = f"C{first}"
    _make_shared(ws, header, len(OTHER_CERPACS_HEADERS), last, dates="D", actions="H")


CERPAC_HEADERS = ["S/N", "EXPAT", "EQ POSITION", "CERPAC EXPIRY", "CERPAC NOTIFICATION #1\n(4 months to expiry)",
                  "CERPAC NOTIFICATION #2\n(1 month to expiry)", "NOTES"]


PERMIT_SHEETS = {R.SRC_TWP: "TWP", R.SRC_BV: "Business Visa"}


def permit_headers(t: R.PermitType) -> list[str]:
    return ["S/N", "Name of expat", t.approval_label, "Expiry date", "Arrival date",
            f"Expected departure date (max {t.stay_days} days from arrival date)", "Actual departure", "NOTES"]


def _permit_sheet(wb, t: R.PermitType, recs: list[Permit], shared: bool = False,
                  actions: dict[str, str] | None = None) -> None:
    """The template's TWP / Business Visa layout (header on row 2), plus the actual departure and notes
    (and, in the shared tracker, the Action status)."""
    ws = wb.create_sheet(PERMIT_SHEETS[t.source])
    header = 2
    headers = permit_headers(t) + ([_ACTION_HEADER] if shared else [])
    for col, h in enumerate(headers, start=1):
        _style_header_cell(ws.cell(row=header, column=col, value=h))
    ws.row_dimensions[header].height = 48
    rows = header + len(recs) + (SPARE_ROWS if shared else 0)
    for i in range(header + 1, rows + 1):
        p = recs[i - header - 1] if i - header - 1 < len(recs) else None
        values = [p.sn, p.expat, p.approval_date, p.expiry, p.arrival] if p else [None] * 5
        values += [f"=IF(E{i}=\"\",\"\",E{i}+{t.stay_days})"]
        values += [p.departed, p.notes or None] if p else [None, None]
        if shared:
            values.append((actions or {}).get(record_key(t.source, p)) if p else None)
        for col, v in enumerate(values, start=1):
            cell = ws.cell(row=i, column=col, value=v)
            cell.border = _BORDER
            if 3 <= col <= 7:
                cell.number_format = _DATE_FMT
    first, last = header + 1, max(header + 1, rows)
    # Red: expired before use, departure overdue, or leaving after the expiry.
    ws.conditional_formatting.add(f"D{first}:D{last}", FormulaRule(
        formula=[f"AND(D{first}<>\"\",E{first}=\"\",D{first}<TODAY())"], font=_RED))
    ws.conditional_formatting.add(f"F{first}:F{last}", FormulaRule(
        formula=[f"AND(E{first}<>\"\",G{first}=\"\",OR(F{first}<TODAY(),AND(D{first}<>\"\",F{first}>D{first})))"],
        font=_RED))
    for idx, w in enumerate([6, 34, 14, 14, 14, 24, 18, 30, 16], start=1):
        ws.column_dimensions[get_column_letter(idx)].width = w
    ws.freeze_panes = f"C{first}"
    if shared:
        _make_shared(ws, header, len(headers), last, dates="CDEG", actions="I")


def _cerpac_sheet(wb, positions: list[EQPosition], cerpacs: list[Cerpac]) -> None:
    """The CERPAC register on its own sheet (for reading; import uses the EQ & CERPAC sheet)."""
    titles = {p.id: p.title for p in positions}
    ws = wb.create_sheet(CERPAC_SHEET)
    ws["B2"] = "CERPAC register"
    ws["B2"].font = Font(bold=True, size=14)
    header = 4
    for col, h in enumerate(CERPAC_HEADERS, start=1):
        _style_header_cell(ws.cell(row=header, column=col, value=h))
    ws.row_dimensions[header].height = 45
    for i, c in enumerate(cerpacs, start=header + 1):
        values = [c.sn, c.expat, titles.get(c.eq_id, R.NO_EQ_POSITION), c.cerpac_expiry,
                  f"=IF(D{i}=\"\",\"\",DATE(YEAR(D{i}), MONTH(D{i})-4, DAY(D{i})))",
                  f"=IF(D{i}=\"\",\"\",DATE(YEAR(D{i}), MONTH(D{i})-1, DAY(D{i})))", c.notes or None]
        for col, v in enumerate(values, start=1):
            cell = ws.cell(row=i, column=col, value=v)
            cell.border = _BORDER
            if col in (4, 5, 6):
                cell.number_format = _DATE_FMT
    first, last = header + 1, max(header + 1, header + len(cerpacs))
    ws.conditional_formatting.add(
        f"D{first}:F{last}", FormulaRule(formula=[f"AND(D{first}<>\"\",D{first}<TODAY())"], font=_RED))
    for idx, w in enumerate([6, 32, 42, 14, 16, 16, 30], start=1):
        ws.column_dimensions[get_column_letter(idx)].width = w
    ws.freeze_panes = f"C{first}"
