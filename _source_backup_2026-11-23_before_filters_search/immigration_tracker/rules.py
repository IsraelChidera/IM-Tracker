"""Business rules from the Excel tracker plus the rules agreed with the client (11 Nov 2026)."""
from __future__ import annotations

import calendar
from dataclasses import dataclass, field
from datetime import date, timedelta

# --- Excel date primitives -------------------------------------------------

def excel_date(year: int, month: int, day: int) -> date:
    """Excel DATE(): month and day overflow roll forward (30-Feb -> 02-Mar)."""
    year += (month - 1) // 12
    month = (month - 1) % 12 + 1
    return date(year, month, 1) + timedelta(days=day - 1)


def add_years(d: date | None, years: int) -> date | None:
    """DATE(YEAR(d)+n, MONTH(d), DAY(d))."""
    return None if d is None else excel_date(d.year + years, d.month, d.day)


def add_months(d: date | None, months: int) -> date | None:
    """DATE(YEAR(d), MONTH(d)+n, DAY(d))."""
    return None if d is None else excel_date(d.year, d.month + months, d.day)


def edate(d: date | None, months: int) -> date | None:
    """Excel EDATE(): clamps to the last day of the target month."""
    if d is None:
        return None
    total = d.year * 12 + (d.month - 1) + months
    y, m = divmod(total, 12)
    m += 1
    return date(y, m, min(d.day, calendar.monthrange(y, m)[1]))


def datedif_months(start: date | None, end: date | None) -> int | None:
    """Excel DATEDIF(start, end, "M"); None where Excel returns #NUM!."""
    if start is None or end is None or end < start:
        return None
    months = (end.year - start.year) * 12 + (end.month - start.month)
    if end.day < start.day:
        months -= 1
    return months


# --- Agreed timing rules (client meeting 11 Nov 2026) ------------------------

EQ_VALIDITY_YEARS = 2          # EQ expiry = most recent FMI approval + 2 years
DEFAULT_LIFESPAN_YEARS = 4     # maximum EQ lifespan from first grant (configurable in Data & Settings)
EQ_NOTIFY_MONTHS = 7           # EQ notification: 7 months before EQ expiry
BLACKOUT_MONTHS = 6            # blackout closes 6 months before EQ expiry
HEADS_UP_MONTHS = 8            # heads-up: 2 months before blackout
CERPAC_NOTIFY_MONTHS = 4       # CERPAC notification #1
CERPAC_FINAL_NOTIFY_MONTHS = 1  # CERPAC notification #2


# --- Status vocabulary -----------------------------------------------------

RENEWABLE = "Renewable"
NOT_RENEWABLE = "Not Renewable"
OPEN = "Open"
CLOSED = "Closed"
VACANT = "Vacant"
NOT_SET = "Not Set"

# EQ status
ST_OK = "On Track"
ST_HEADS_UP = "Heads-up"
ST_NOTIFY = "EQ Notify"
ST_BLACKOUT = "EQ Blackout"
ST_EXPIRED = "EQ Expired"
EQ_STATUSES = [ST_OK, ST_HEADS_UP, ST_NOTIFY, ST_BLACKOUT, ST_EXPIRED, NOT_SET]

# Renewal lifecycle of an EQ: separates "will become non-renewable" from "expired and cannot be renewed".
LC_RENEWABLE = "Renewable"
LC_FINAL_TERM = "Final term"
LC_EXPIRED_RENEWABLE = "Expired – renewable"
LC_EXPIRED_FINAL = "Expired – non-renewable"
LIFECYCLES = [LC_RENEWABLE, LC_FINAL_TERM, LC_EXPIRED_RENEWABLE, LC_EXPIRED_FINAL]

CERPAC_VALID = "Valid"
CERPAC_NOTIFY = "4-month notice"
CERPAC_FINAL_NOTIFY = "1-month notice"
CERPAC_EXPIRED = "CERPAC Expired"
CERPAC_MISSING = NOT_SET
CERPAC_STATUSES = [CERPAC_VALID, CERPAC_NOTIFY, CERPAC_FINAL_NOTIFY, CERPAC_EXPIRED, CERPAC_MISSING]
NO_EQ_POSITION = "No EQ position"  # a CERPAC not (or no longer) linked to an EQ position


def is_vacant(expat: str | None) -> bool:
    return not expat or expat.strip().lower() == "vacant"


def lifecycle(expiry: date | None, lifespan_end: date | None, today: date) -> str | None:
    """Renewal position of an EQ: renewable, final term, or expired (renewable or not)."""
    if expiry is None or lifespan_end is None:
        return None
    if expiry < today:
        return LC_EXPIRED_FINAL if expiry >= lifespan_end or today >= lifespan_end else LC_EXPIRED_RENEWABLE
    return LC_FINAL_TERM if expiry >= lifespan_end else LC_RENEWABLE


def eq_status(expiry: date | None, today: date, heads_up: bool = True) -> str:
    """On Track → Heads-up (8 months) → EQ Notify (7 months) → EQ Blackout (6 months) → EQ Expired."""
    if expiry is None:
        return NOT_SET
    if expiry < today:
        return ST_EXPIRED
    if expiry <= edate(today, BLACKOUT_MONTHS):
        return ST_BLACKOUT
    if today >= add_months(expiry, -EQ_NOTIFY_MONTHS):
        return ST_NOTIFY
    if heads_up and today >= add_months(expiry, -HEADS_UP_MONTHS):
        return ST_HEADS_UP
    return ST_OK


def cerpac_status(cerpac_expiry: date | None, today: date) -> str:
    if cerpac_expiry is None:
        return CERPAC_MISSING
    if cerpac_expiry < today:
        return CERPAC_EXPIRED
    if today >= add_months(cerpac_expiry, -CERPAC_FINAL_NOTIFY_MONTHS):
        return CERPAC_FINAL_NOTIFY
    if today >= add_months(cerpac_expiry, -CERPAC_NOTIFY_MONTHS):
        return CERPAC_NOTIFY
    return CERPAC_VALID


# --- EQ positions (columns A-M of the EQ & CERPAC sheet) ---------------------

@dataclass
class EQComputed:
    expiry: date | None = None                 # E  EQ expiry
    validity_ncdmb: date | None = None         # F
    validity: date | None = None               # G  lifespan end (first grant + lifespan)
    renewable: str | None = None               # H
    blackout: str | None = None                # I
    blackout_date: date | None = None          # J
    shelf_life_months: int | None = None       # K
    eq_notification: date | None = None        # L  EQ notification (7 months)
    lead_to_blackout: date | None = None       # M  heads-up (8 months)
    status: str = NOT_SET
    lifecycle: str | None = None
    vacant: bool = False                       # no CERPAC holder on this position


def compute_eq(first_grant: date | None, fmi_approval: date | None, today: date,
               lifespan_years: int = DEFAULT_LIFESPAN_YEARS, expat: str | None = None) -> EQComputed:
    """`expat` is the holder of the position (from the CERPAC records); blank = vacant."""
    c = EQComputed(vacant=is_vacant(expat))
    c.expiry = add_years(fmi_approval, EQ_VALIDITY_YEARS)
    c.validity_ncdmb = add_years(first_grant, lifespan_years)
    c.validity = add_years(first_grant, lifespan_years)
    if c.expiry and c.validity:
        c.renewable = RENEWABLE if c.expiry < c.validity else NOT_RENEWABLE
    if c.expiry:
        c.blackout = CLOSED if c.expiry <= edate(today, BLACKOUT_MONTHS) else OPEN
        c.blackout_date = add_months(c.expiry, -BLACKOUT_MONTHS)
        c.eq_notification = add_months(c.expiry, -EQ_NOTIFY_MONTHS)
        c.lead_to_blackout = add_months(c.expiry, -HEADS_UP_MONTHS)
        target = c.expiry if c.renewable == NOT_RENEWABLE or c.validity is None else c.validity
        c.shelf_life_months = datedif_months(today, target)
    c.status = eq_status(c.expiry, today)
    c.lifecycle = lifecycle(c.expiry, c.validity, today)
    return c


# --- CERPACs (columns N-P of the EQ & CERPAC sheet) ----------------------------

@dataclass
class CerpacComputed:
    notification: date | None = None           # P  CERPAC notification #1 (4 months)
    final_notification: date | None = None     # CERPAC notification #2 (1 month)
    status: str = CERPAC_MISSING


def compute_cerpac(cerpac_expiry: date | None, today: date) -> CerpacComputed:
    return CerpacComputed(add_months(cerpac_expiry, -CERPAC_NOTIFY_MONTHS),
                          add_months(cerpac_expiry, -CERPAC_FINAL_NOTIFY_MONTHS),
                          cerpac_status(cerpac_expiry, today))


# --- Milestones ---------------------------------------------------------------
# What the app tracks. To track something new later, add a source here, its milestones below, and build its
# events in services.TrackerService._build_events.

SRC_EQ = "EQ"
SRC_CERPAC = "CERPAC"
SOURCES = (SRC_EQ, SRC_CERPAC)

EV_HEADS_UP = "EQ blackout heads-up"
EV_EQ_NOTIFY = "EQ notification (7 months)"
EV_BLACKOUT = "EQ blackout starts"
EV_EXPIRY = "EQ expiry"
EV_CERPAC_NOTIFY = "CERPAC notification (4 months)"
EV_CERPAC_FINAL_NOTIFY = "CERPAC notification (1 month)"
EV_CERPAC_EXPIRY = "CERPAC expiry"

# Notices are sent once when their date is reached (until the expiry passes).
NOTICE_KINDS = (EV_EQ_NOTIFY, EV_CERPAC_NOTIFY, EV_CERPAC_FINAL_NOTIFY)
EXPIRY_KINDS = (EV_EXPIRY, EV_CERPAC_EXPIRY)
ALL_KINDS = (EV_EQ_NOTIFY, EV_CERPAC_NOTIFY, EV_CERPAC_FINAL_NOTIFY, EV_EXPIRY, EV_CERPAC_EXPIRY, EV_BLACKOUT,
             EV_HEADS_UP)

STATE_UPCOMING = "Upcoming"
STATE_DUE = "Due now"
STATE_EXPIRED = "Expired"
STATE_PASSED = "Passed"
EVENT_STATES = [STATE_DUE, STATE_UPCOMING, STATE_EXPIRED, STATE_PASSED]


@dataclass(order=True)
class Event:
    when: date
    kind: str = field(compare=False)
    position: str = field(compare=False)
    person: str = field(compare=False)
    source: str = field(compare=False)
    record_id: int = field(compare=False)
    anchor: date | None = field(compare=False, default=None)  # the expiry this milestone leads up to
    detail: str = field(compare=False, default="")
    client_id: int | None = field(compare=False, default=None)

    def state(self, today: date) -> str:
        if self.when > today:
            return STATE_UPCOMING
        if self.anchor and self.anchor >= today:
            return STATE_DUE
        return STATE_EXPIRED if self.kind in EXPIRY_KINDS else STATE_PASSED


