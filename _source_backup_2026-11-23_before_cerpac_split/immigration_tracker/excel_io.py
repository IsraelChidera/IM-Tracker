"""Import from / export to the 'EQ & CERPAC Tracker' sheet of the original Excel workbook.

Only EQ positions and their CERPACs are tracked. Other sheets in a workbook (such as the client's "EEPNL QUOTAS"
register) are ignored on import.
"""
from __future__ import annotations

import zipfile
from dataclasses import dataclass, field
from datetime import date, datetime

import openpyxl
from openpyxl.formatting.rule import CellIsRule, FormulaRule
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from openpyxl.utils.datetime import from_excel
from openpyxl.utils.exceptions import InvalidFileException

from . import rules as R
from .db import EQPosition

EQ_SHEET = "EQ & CERPAC Tracker"


@dataclass
class ImportReport:
    positions: list[EQPosition] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    sheet: str = ""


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
    ("expat", lambda h: h == "EXPAT"),
    ("cerpac", lambda h: h == "CERPAC EXPIRY"),
    ("notes", lambda h: h == "NOTES"),  # written by export_workbook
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


def import_workbook(path: str) -> ImportReport:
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
    _read_positions(wb[sheet], header_row, cols, rep)
    if not rep.positions:
        raise ImportFailed("The EQ & CERPAC columns were found but no rows contain a position title. "
                           "Your current data has not been changed.")
    return rep


def _val(ws, row: int, cols: dict[str, int], name: str):
    col = cols.get(name)
    return ws.cell(row=row, column=col).value if col else None


def _read_positions(ws, header_row: int, cols: dict[str, int], rep: ImportReport) -> None:
    name = ws.title
    for r in range(header_row + 1, ws.max_row + 1):
        title = _text(_val(ws, r, cols, "title"))
        if not title:
            continue
        p = EQPosition(
            id=None, sn=_sn(_val(ws, r, cols, "sn")), title=title,
            first_grant=_as_date(_val(ws, r, cols, "first_grant")),
            fmi_approval=_as_date(_val(ws, r, cols, "fmi")),
            expat=_text(_val(ws, r, cols, "expat")),
            cerpac_expiry=_as_date(_val(ws, r, cols, "cerpac")),
            notes=_text(_val(ws, r, cols, "notes")),
        )
        if R.is_vacant(p.expat):
            p.expat = ""
        if p.first_grant is None or p.fmi_approval is None:
            rep.warnings.append(f"{name} row {r} ({title}): missing or unreadable first grant / FMI approval date")
        _check_dates(rep, f"{name} row {r} ({title})", first_grant=p.first_grant, FMI_approval=p.fmi_approval,
                     CERPAC_expiry=p.cerpac_expiry)
        if p.first_grant and p.fmi_approval and p.fmi_approval < p.first_grant:
            rep.warnings.append(f"{name} row {r} ({title}): FMI approval is earlier than the first grant")
        if p.cerpac_expiry is None and not R.is_vacant(p.expat):
            rep.warnings.append(f"{name} row {r} ({p.expat}): no CERPAC expiry date")
        rep.positions.append(p)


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
        "EQ NOTIFICATION\n(7 months to EQ expiry)", "LEAD TIME TO BLACKOUT \n(2 months heads up to Blackout)",
        "EXPAT", "CERPAC EXPIRY", "CERPAC NOTIFICATION #1\n(4 months to expiry)",
        "CERPAC NOTIFICATION #2\n(1 month to expiry)", "NOTES",
    ]


EQ_HEADERS = eq_headers()
EQ_HEADER_ROW = 7


def _style_header_cell(c) -> None:
    c.fill, c.font, c.border = _HEADER_FILL, _HEADER_FONT, _BORDER
    c.alignment = Alignment(wrap_text=True, vertical="center", horizontal="center")


def export_workbook(path: str, positions: list[EQPosition], lifespan_years: int = R.DEFAULT_LIFESPAN_YEARS) -> None:
    """Writes inputs + the original Excel formulas in the original layout so the file stays live in Excel."""
    n = lifespan_years
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = EQ_SHEET
    ws["B2"] = "Expatriate Quota & CERPAC Tracker"
    ws["B2"].font = Font(bold=True, size=14)
    for col, h in enumerate(eq_headers(n), start=1):
        _style_header_cell(ws.cell(row=EQ_HEADER_ROW, column=col, value=h))
    ws.row_dimensions[EQ_HEADER_ROW].height = 90
    for i, p in enumerate(positions, start=EQ_HEADER_ROW + 1):
        values = [
            p.sn, p.title, p.first_grant, p.fmi_approval,
            f"=IF(D{i}=\"\",\"\",DATE(YEAR(D{i})+2, MONTH(D{i}), DAY(D{i})))",
            f"=IF(C{i}=\"\",\"\",DATE(YEAR(C{i})+{n}, MONTH(C{i}), DAY(C{i})))",
            f"=IF(C{i}=\"\",\"\",DATE(YEAR(C{i})+{n}, MONTH(C{i}), DAY(C{i})))",
            f"=IF(OR(E{i}=\"\",G{i}=\"\"),\"\",IF(E{i}<G{i}, \"Renewable\", \"Not Renewable\"))",
            f"=IF(E{i}=\"\",\"\",IF(E{i}<=EDATE(TODAY(),6),\"Closed\",\"Open\"))",
            f"=IF(E{i}=\"\",\"\",DATE(YEAR(E{i}), MONTH(E{i})-6, DAY(E{i})))",
            f"=IFERROR(IF(H{i}=\"Not Renewable\", DATEDIF(TODAY(), E{i}, \"M\"), DATEDIF(TODAY(),G{i},\"M\")),\"Expired\")",
            f"=IF(E{i}=\"\",\"\",DATE(YEAR(E{i}), MONTH(E{i})-7, DAY(E{i})))",
            f"=IF(E{i}=\"\",\"\",DATE(YEAR(E{i}), MONTH(E{i})-8, DAY(E{i})))",
            p.expat or "Vacant", p.cerpac_expiry,
            f"=IF(O{i}=\"\",\"\",DATE(YEAR(O{i}), MONTH(O{i})-4, DAY(O{i})))",
            f"=IF(O{i}=\"\",\"\",DATE(YEAR(O{i}), MONTH(O{i})-1, DAY(O{i})))",
            p.notes or None,
        ]
        for col, v in enumerate(values, start=1):
            c = ws.cell(row=i, column=col, value=v)
            c.border = _BORDER
            if col in (3, 4, 5, 6, 7, 10, 12, 13, 15, 16, 17):
                c.number_format = _DATE_FMT
    first = EQ_HEADER_ROW + 1
    last = max(first, EQ_HEADER_ROW + len(positions))
    ws.conditional_formatting.add(f"H{first}:H{last}", CellIsRule(operator="equal", formula=['"Not Renewable"'], font=_RED))
    ws.conditional_formatting.add(f"I{first}:I{last}", CellIsRule(operator="equal", formula=['"Closed"'], font=_RED))
    ws.conditional_formatting.add(f"N{first}:N{last}", CellIsRule(operator="equal", formula=['"Vacant"'], font=_RED))
    for a, b in (("J", "J"), ("L", "M"), ("O", "Q")):
        ws.conditional_formatting.add(
            f"{a}{first}:{b}{last}", FormulaRule(formula=[f"AND({a}{first}<>\"\",{a}{first}<TODAY())"], font=_RED))
    widths = [6, 42, 14, 14, 14, 14, 14, 16, 18, 14, 12, 14, 14, 20, 14, 14, 14, 30]
    for idx, w in enumerate(widths, start=1):
        ws.column_dimensions[get_column_letter(idx)].width = w
    ws.freeze_panes = f"C{first}"
    wb.save(path)
