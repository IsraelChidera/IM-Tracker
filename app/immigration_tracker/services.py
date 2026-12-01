"""Joins stored records with computed rules for the UI: rows, milestones, action items and dashboard tiles.

The app tracks EQ (Expatriate Quota) positions, CERPACs, Temporary Work Permits (TWP) and business visas as separate
registers. A CERPAC belongs to an
expat and may be linked to the EQ position that expat holds; a position with no linked CERPAC is vacant.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, timedelta

from . import rules as R
from .db import Cerpac, Database, EQPosition, Permit


def fmt(d: date | None) -> str:
    return d.strftime("%d-%b-%Y") if d else "—"


@dataclass
class EQRow:
    rec: EQPosition
    calc: R.EQComputed
    expat: str = ""      # holder(s) of the position, from the linked CERPAC records; blank = vacant
    cerpac_expiry: date | None = None  # CERPAC expiry of the holder (the earliest, if several)


@dataclass
class CerpacRow:
    rec: Cerpac
    calc: R.CerpacComputed
    eq: EQRow | None = None  # the EQ position the expat holds

    @property
    def position(self) -> str:
        return self.eq.rec.title if self.eq else R.NO_EQ_POSITION

    @property
    def eq_status(self) -> str:
        return self.eq.calc.status if self.eq else R.NO_EQ_POSITION


@dataclass
class PermitRow:
    rec: Permit
    calc: R.PermitComputed
    type: R.PermitType


@dataclass
class ActionItem:
    source: str          # one of rules.SOURCES
    position: str        # EQ position title (for a CERPAC: the position the expat holds)
    person: str
    expiry: date | None
    status: str
    trigger: str         # why it is flagged, with the trigger date
    next_step: str
    record_id: int
    page: str            # page key to open the record (rules.PAGE_OF)
    client_id: int | None = None

    @property
    def search(self) -> str:
        """Text that finds the record on its page."""
        return self.position if self.page == "eq" else self.person


@dataclass
class Tile:
    key: str
    group: str
    title: str
    tone: str
    count: int
    hint: str
    tooltip: str
    page: str
    filters: dict = field(default_factory=dict)


TILE_GROUPS = [
    ("eq", "Expatriate Quota (EQ) positions", "EQ expiry = most recent FMI approval + 2 years"),
    ("cerpac", "CERPAC", "Notices at 4 months and 1 month before CERPAC expiry"),
    *((p.page, p.plural, f"Expected departure = arrival + {p.stay_days} days · notice {p.notice_days} days before")
      for p in R.PERMIT_TYPES),
]


class TrackerService:
    """Records, milestones and dashboard figures for one client, or for every active client (client_id None)."""

    def __init__(self, db: Database, today: date | None = None, client_id: int | None = None):
        self.db = db
        self._today = today
        self.client_id = client_id
        self.reload()

    def set_client(self, client_id: int | None) -> None:
        self.client_id = client_id
        self.reload()

    def client_name(self, client_id: int | None) -> str:
        return self.client_names.get(client_id, "")

    @property
    def today(self) -> date:
        return self._today or date.today()

    @property
    def lifespan_years(self) -> int:
        """Maximum EQ lifespan from first grant (setting key kept from earlier versions)."""
        try:
            return max(1, int(self.db.get_setting("quota_lifespan_years")))
        except ValueError:
            return R.DEFAULT_LIFESPAN_YEARS

    def reload(self) -> None:
        t, life = self.today, self.lifespan_years
        self.client_names = {c.id: c.name for c in self.db.clients(active_only=False)}
        cerpacs = self.db.cerpacs(self.client_id)
        holders: dict[int, list[str]] = {}
        cerpac_dates: dict[int, list[date]] = {}
        for c in cerpacs:
            if c.eq_id is not None:
                holders.setdefault(c.eq_id, []).append(c.expat or "(name not set)")
                if c.cerpac_expiry:
                    cerpac_dates.setdefault(c.eq_id, []).append(c.cerpac_expiry)
        self.eq_rows = []
        for p in self.db.eq_positions(self.client_id):
            expat = " / ".join(holders.get(p.id, []))
            self.eq_rows.append(EQRow(p, R.compute_eq(p.first_grant, p.fmi_approval, t, life, expat, p.day_before),
                                      expat, min(cerpac_dates.get(p.id, []), default=None)))
        by_id = {r.rec.id: r for r in self.eq_rows}
        self.cerpac_rows = [CerpacRow(c, R.compute_cerpac(c.cerpac_expiry, t), by_id.get(c.eq_id))
                            for c in cerpacs]
        self.permit_rows: dict[str, list[PermitRow]] = {
            p.source: [PermitRow(rec, R.compute_permit(p, rec.expiry, rec.arrival, rec.departed, t), p)
                       for rec in self.db.permits(p.source, self.client_id)] for p in R.PERMIT_TYPES}
        self.events = self._build_events()
        self._action_items: list[ActionItem] | None = None  # derived lists, built on first use after a reload
        self._tiles: list[Tile] | None = None

    @property
    def has_records(self) -> bool:
        return bool(self.eq_rows or self.cerpac_rows or any(self.permit_rows.values()))

    # --- milestones ------------------------------------------------------------

    def _renewal_note(self, lc: str | None, lifespan_end: date | None) -> str:
        if lc in (R.LC_FINAL_TERM, R.LC_EXPIRED_FINAL):
            return f"Final term: reaches the {self.lifespan_years}-year lifespan ({fmt(lifespan_end)}), cannot be renewed"
        if lc in (R.LC_RENEWABLE, R.LC_EXPIRED_RENEWABLE):
            return f"Renewable until lifespan ends {fmt(lifespan_end)}"
        return ""

    def _build_events(self) -> list[R.Event]:
        ev: list[R.Event] = []
        for r in self.eq_rows:
            p, c = r.rec, r.calc
            person = r.expat or R.VACANT
            if c.expiry:
                renew = self._renewal_note(c.lifecycle, c.validity)
                action = ("start EQ renewal" if c.lifecycle == R.LC_RENEWABLE
                          else "plan replacement or exit (not renewable)")
                ev += [
                    R.Event(c.lead_to_blackout, R.EV_HEADS_UP, p.title, person, R.SRC_EQ, p.id, c.blackout_date,
                            f"Blackout closes {fmt(c.blackout_date)} (2 months away). EQ expires {fmt(c.expiry)}."),
                    R.Event(c.eq_notification, R.EV_EQ_NOTIFY, p.title, person, R.SRC_EQ, p.id, c.expiry,
                            f"EQ expires {fmt(c.expiry)} in 12 months: {action}."),
                    R.Event(c.blackout_date, R.EV_BLACKOUT, p.title, person, R.SRC_EQ, p.id, c.expiry,
                            f"EQ expires {fmt(c.expiry)} in 6 months: no new expat or CERPAC renewal on this EQ."),
                    R.Event(c.expiry, R.EV_EXPIRY, p.title, person, R.SRC_EQ, p.id, c.expiry,
                            f"EQ expires {fmt(c.expiry)}. {renew}."),
                ]
        for r in self.cerpac_rows:
            cp, c, exp = r.rec, r.calc, r.rec.cerpac_expiry
            if not exp:
                continue
            person, pos = cp.expat or "(name not set)", r.position
            ev += [
                R.Event(c.notification, R.EV_CERPAC_NOTIFY, pos, person, R.SRC_CERPAC, cp.id, exp,
                        f"CERPAC expires {fmt(exp)} in 4 months: notify the expat and start the renewal."
                        + self._eq_warning(r)),
                R.Event(c.final_notification, R.EV_CERPAC_FINAL_NOTIFY, pos, person, R.SRC_CERPAC, cp.id, exp,
                        f"CERPAC expires {fmt(exp)} in 1 month: confirm the renewal is filed." + self._eq_warning(r)),
                R.Event(exp, R.EV_CERPAC_EXPIRY, pos, person, R.SRC_CERPAC, cp.id, exp,
                        f"CERPAC expires {fmt(exp)}."),
            ]
        for rows in self.permit_rows.values():
            for r in rows:
                ev += self._permit_events(r)
        self._stamp_clients(ev)
        return sorted(ev)

    @staticmethod
    def _permit_note(r: PermitRow) -> str:
        if not r.calc.conflict:
            return ""
        return (f" Note: the {r.type.name} expires {fmt(r.rec.expiry)}, before the expected departure "
                f"{fmt(r.calc.departure)}; confirm the permitted stay.")

    def _permit_events(self, r: PermitRow) -> list[R.Event]:
        """The departure once an arrival is recorded, otherwise the expiry of the unused document. A document that
        expires before the expected departure gets both."""
        p, rec, c = r.type, r.rec, r.calc
        if c.due is None:
            return []
        person = rec.expat or "(name not set)"

        def event(when, kind, anchor, detail):
            return R.Event(when, kind, p.name, person, p.source, rec.id, anchor, detail)

        ev = []
        if c.used:
            ev += [
                event(c.notice, p.ev_departure_notify, c.departure,
                      f"Expected departure {fmt(c.departure)} is {p.notice_days} days away: confirm travel plans or "
                      "arrange an extension." + self._permit_note(r)),
                event(c.departure, p.ev_departure, c.departure,
                      f"Expected departure {fmt(c.departure)} ({p.stay_days} days from arrival): confirm the expat "
                      "has left and record the departure date."),
            ]
        if not c.used or c.conflict:
            step = ("confirm the permitted stay or arrange an extension" if c.used
                    else "record the arrival date, or apply again if it is still needed")
            ev += [
                event(rec.expiry - timedelta(days=p.notice_days), p.ev_expiry_notify, rec.expiry,
                      f"{p.name} expires {fmt(rec.expiry)} in {p.notice_days} days: {step}."),
                event(rec.expiry, p.ev_expiry, rec.expiry, f"{p.name} expires {fmt(rec.expiry)}: {step}."),
            ]
        return ev

    @staticmethod
    def _eq_warning(r: CerpacRow) -> str:
        """CERPAC renewal depends on the EQ position: none during the EQ blackout or after the EQ expires."""
        if r.eq is None:
            return " Not linked to an EQ position: link it on the CERPAC page."
        if r.eq.calc.status == R.ST_BLACKOUT:
            return (f" Note: the EQ ({r.eq.rec.title}) is in blackout, so the CERPAC can't be renewed on it until "
                    "the EQ is renewed.")
        if r.eq.calc.status == R.ST_EXPIRED:
            return (f" Note: the EQ ({r.eq.rec.title}) has expired, so the CERPAC can't be renewed on it until "
                    "the EQ is renewed.")
        return ""

    def _stamp_clients(self, items) -> None:
        """Give milestones / action items the client of the record they come from."""
        clients = {(R.SRC_EQ, r.rec.id): r.rec.client_id for r in self.eq_rows}
        clients.update({(R.SRC_CERPAC, r.rec.id): r.rec.client_id for r in self.cerpac_rows})
        for source, rows in self.permit_rows.items():
            clients.update({(source, r.rec.id): r.rec.client_id for r in rows})
        for it in items:
            it.client_id = clients.get((it.source, it.record_id))

    def upcoming_events(self, window_days: int) -> list[R.Event]:
        """Milestones from today up to `window_days` ahead."""
        t = self.today
        return [e for e in self.events if 0 <= (e.when - t).days <= window_days]

    # --- action required ---------------------------------------------------------

    def action_items(self) -> list[ActionItem]:
        if self._action_items is None:
            self._action_items = self._build_action_items()
        return list(self._action_items)

    def _build_action_items(self) -> list[ActionItem]:
        items: list[ActionItem] = []
        life = self.lifespan_years
        for r in self.eq_rows:
            p, c = r.rec, r.calc
            person = r.expat or R.VACANT
            final = c.lifecycle in (R.LC_FINAL_TERM, R.LC_EXPIRED_FINAL)
            eq_item = None
            if c.status == R.ST_EXPIRED:
                eq_item = (f"EQ expired on {fmt(c.expiry)}",
                           f"Cannot be renewed (past the {life}-year lifespan): close the position or apply for a "
                           "new EQ" if final else
                           "Renew now (still within lifespan) or update the FMI approval date if already renewed")
            elif c.status == R.ST_BLACKOUT:
                eq_item = (f"Blackout since {fmt(c.blackout_date)} (6 months to EQ expiry)",
                           "Final term: plan replacement or exit before expiry" if final
                           else "Renewal must be in progress; no new expat or CERPAC renewal on this EQ")
            elif c.status == R.ST_NOTIFY:
                eq_item = (f"12-month notification reached on {fmt(c.eq_notification)}",
                           "Final term (not renewable): plan replacement or exit" if final
                           else "Start the EQ renewal before the blackout on " + fmt(c.blackout_date))
            if eq_item:
                items.append(ActionItem(R.SRC_EQ, p.title, person, c.expiry, c.status, *eq_item, p.id, "eq"))
        for r in self.cerpac_rows:
            cp, c, exp = r.rec, r.calc, r.rec.cerpac_expiry
            flagged = {
                R.CERPAC_EXPIRED: (f"CERPAC expired on {fmt(exp)}", "Renew the CERPAC or record the new expiry date"),
                R.CERPAC_FINAL_NOTIFY: (f"1-month notice reached on {fmt(c.final_notification)}",
                                        "Confirm the CERPAC renewal has been filed"),
                R.CERPAC_NOTIFY: (f"4-month notice reached on {fmt(c.notification)}",
                                  "Notify the expat and start the CERPAC renewal"),
            }.get(c.status)
            if flagged:
                trigger, step = flagged
                items.append(ActionItem(R.SRC_CERPAC, r.position, cp.expat or "(name not set)", exp, c.status,
                                        trigger, step + "." + self._eq_warning(r), cp.id, "cerpac"))
        for rows in self.permit_rows.values():
            for r in rows:
                items += self._permit_actions(r)
        self._stamp_clients(items)
        return sorted(items, key=lambda a: (a.expiry or date.max, a.source, a.position))

    def _permit_actions(self, r: PermitRow) -> list[ActionItem]:
        p, rec, c = r.type, r.rec, r.calc
        note, status, due = self._permit_note(r), c.status, c.due
        if status == R.PT_OVERSTAY:
            why, step = (f"Expected departure {fmt(c.departure)} has passed ({p.stay_days} days from arrival)",
                         "Confirm the expat has left and record the departure date, or regularise the stay.")
        elif status == R.PT_DUE:
            why, step = (f"Departure notice reached on {fmt(c.notice)} ({p.notice_days} days before departure)",
                         "Confirm travel plans or arrange an extension." + note)
        elif status == R.PT_EXPIRED:
            why, step = (f"{p.name} expired on {fmt(rec.expiry)} with no valid arrival recorded",
                         "Record the arrival date if it was used; otherwise apply again if it is still needed.")
        elif status == R.PT_EXPIRING:
            why, step = (f"Expiry notice reached on {fmt(c.notice)} and no valid arrival is recorded",
                         "Record the arrival date, or apply again if it is still needed.")
        elif c.conflict:
            status, due = R.PT_CONFLICT, rec.expiry
            why, step = (f"Expires {fmt(rec.expiry)}, before the expected departure {fmt(c.departure)}",
                         "Confirm the permitted stay: plan to leave by the expiry or arrange an extension.")
        else:
            return []
        return [ActionItem(p.source, p.name, rec.expat or "(name not set)", due, status, why, step, rec.id, p.page)]

    # --- dashboard -----------------------------------------------------------------

    def tiles(self) -> list[Tile]:
        if self._tiles is None:
            self._tiles = self._build_tiles()
        return list(self._tiles)

    def _build_tiles(self) -> list[Tile]:
        eq, cp = self.eq_rows, self.cerpac_rows

        def n_eq(pred):
            return sum(1 for r in eq if pred(r.calc))

        def n_cp(status):
            return sum(1 for r in cp if r.calc.status == status)

        life = self.lifespan_years
        exp_ren = n_eq(lambda c: c.lifecycle == R.LC_EXPIRED_RENEWABLE)
        exp_fin = n_eq(lambda c: c.lifecycle == R.LC_EXPIRED_FINAL)
        return [
            Tile("eq_total", "eq", "EQ positions", "blue", len(eq),
                 f"{n_eq(lambda c: c.lifecycle == R.LC_RENEWABLE)} renewable · {n_eq(lambda c: c.vacant)} vacant",
                 "All EQ positions", "eq"),
            Tile("eq_notify", "eq", "EQ notification due", "amber", n_eq(lambda c: c.status == R.ST_NOTIFY),
                 "12 months to EQ expiry reached", "EQ notification date (EQ expiry − 12 months) has passed; "
                 "blackout not yet started", "eq", {"status": R.ST_NOTIFY}),
            Tile("eq_blackout", "eq", "EQ in blackout", "orange", n_eq(lambda c: c.status == R.ST_BLACKOUT),
                 "≤ 6 months to EQ expiry", "Blackout closes 6 months before EQ expiry: no new expat or CERPAC "
                 "renewal on this EQ", "eq", {"status": R.ST_BLACKOUT}),
            Tile("eq_expired", "eq", "Expired EQs", "red", n_eq(lambda c: c.status == R.ST_EXPIRED),
                 f"{exp_ren} renewable · {exp_fin} cannot be renewed",
                 "EQ expiry date (FMI approval + 2 years) is in the past", "eq", {"status": R.ST_EXPIRED}),
            Tile("eq_final", "eq", "Final-term EQs", "purple", n_eq(lambda c: c.lifecycle == R.LC_FINAL_TERM),
                 "Active, non-renewable once expired",
                 f"Still active, but the EQ expiry reaches the {life}-year lifespan from first grant",
                 "eq", {"renewal": R.LC_FINAL_TERM}),

            Tile("cerpac_total", "cerpac", "CERPACs", "blue", len(cp),
                 f"{n_cp(R.CERPAC_VALID)} valid · {sum(1 for r in cp if r.eq is None)} without an EQ position",
                 "All CERPAC records (one per expat)", "cerpac"),
            Tile("cerpac_4", "cerpac", "CERPAC 4-month notice", "amber", n_cp(R.CERPAC_NOTIFY),
                 "Expires in 1–4 months", "CERPAC expiry − 4 months has passed", "cerpac",
                 {"status": R.CERPAC_NOTIFY}),
            Tile("cerpac_1", "cerpac", "CERPAC 1-month notice", "orange", n_cp(R.CERPAC_FINAL_NOTIFY),
                 "Expires within 1 month", "CERPAC expiry − 1 month has passed", "cerpac",
                 {"status": R.CERPAC_FINAL_NOTIFY}),
            Tile("cerpac_expired", "cerpac", "Expired CERPACs", "red", n_cp(R.CERPAC_EXPIRED),
                 "CERPAC expiry date has passed", "CERPAC expiry is in the past", "cerpac",
                 {"status": R.CERPAC_EXPIRED}),
            Tile("cerpac_missing", "cerpac", "CERPAC date missing", "grey", n_cp(R.CERPAC_MISSING),
                 "No CERPAC expiry recorded", "Add the CERPAC expiry so notices can be sent", "cerpac",
                 {"status": R.CERPAC_MISSING}),
            *(t for p in R.PERMIT_TYPES for t in self._permit_tiles(p)),
        ]

    def _permit_tiles(self, p: R.PermitType) -> list[Tile]:
        rows = self.permit_rows[p.source]
        n = {s: sum(1 for r in rows if r.calc.status == s) for s in R.PERMIT_STATUSES}

        def tile(key, title, tone, count, hint, tooltip, status=None):
            return Tile(f"{p.page}_{key}", p.page, title, tone, count, hint, tooltip, p.page,
                        {"status": status} if status else {})

        return [
            tile("total", p.plural, "blue", len(rows),
                 f"{n[R.PT_IN_COUNTRY] + n[R.PT_DUE] + n[R.PT_OVERSTAY]} in country · {n[R.PT_AWAITING]} awaiting "
                 f"arrival · {n[R.PT_DEPARTED]} departed", f"All {p.plural}"),
            tile("due", f"{p.short} departure due", "amber", n[R.PT_DUE], f"Within {p.notice_days} days",
                 f"In country, expected departure (arrival + {p.stay_days} days) within {p.notice_days} days", R.PT_DUE),
            tile("overstay", f"{p.short} overstay", "red", n[R.PT_OVERSTAY], "No departure recorded",
                 "The expected departure has passed and no actual departure is recorded", R.PT_OVERSTAY),
            tile("conflict", f"{p.short} expires before departure", "orange",
                 sum(1 for r in rows if r.calc.conflict), "Check the permitted stay",
                 "The expiry date is earlier than the expected departure date", R.PT_CONFLICT),
            tile("expiring", f"{p.short} expiring unused", "orange", n[R.PT_EXPIRING],
                 f"Expires within {p.notice_days} days", "No arrival recorded and the expiry is close", R.PT_EXPIRING),
            tile("expired", f"{p.short} expired unused", "red", n[R.PT_EXPIRED], "No arrival recorded",
                 "The expiry date passed without a recorded arrival", R.PT_EXPIRED),
            tile("missing", f"{p.short} dates missing", "grey", n[R.NOT_SET], "No expiry or arrival recorded",
                 "Add the dates so notices can be sent", R.NOT_SET),
        ]

    def expiries_by_month(self, months: int = 24) -> list[tuple]:
        """[(label, EQ, CERPAC, TWP, business visa expiries)] for the next N months (order of rules.SOURCES).
        Departed TWP / visa holders are left out."""
        t = self.today
        buckets = []
        for i in range(months):
            m = t.month - 1 + i
            buckets.append((t.year + m // 12, m % 12 + 1))
        index = {b: i for i, b in enumerate(buckets)}
        dates = [[r.calc.expiry for r in self.eq_rows], [r.rec.cerpac_expiry for r in self.cerpac_rows]]
        dates += [[r.rec.expiry for r in self.permit_rows[p.source] if r.calc.status != R.PT_DEPARTED]
                  for p in R.PERMIT_TYPES]
        counts = [[0] * months for _ in dates]
        for n, values in zip(counts, dates):
            for d in values:
                if d and (k := index.get((d.year, d.month))) is not None:
                    n[k] += 1
        return [(date(y, m, 1).strftime("%b %y"), *(n[i] for n in counts)) for i, (y, m) in enumerate(buckets)]

    def departures_by_week(self, weeks: int = 16) -> list[tuple]:
        """[(week starting, TWP, business visa expected departures)] from this week (Monday) on."""
        start = self.today - timedelta(days=self.today.weekday())
        counts = [[0] * weeks for _ in R.PERMIT_TYPES]
        for n, p in zip(counts, R.PERMIT_TYPES):
            for r in self.permit_rows[p.source]:
                d = r.calc.departure
                if d and r.calc.status != R.PT_DEPARTED and 0 <= (k := (d - start).days // 7) < weeks:
                    n[k] += 1
        return [((start + timedelta(weeks=i)).strftime("%d %b"), *(n[i] for n in counts)) for i in range(weeks)]
