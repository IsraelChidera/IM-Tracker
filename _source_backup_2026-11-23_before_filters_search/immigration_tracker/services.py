"""Joins stored records with computed rules for the UI: rows, milestones, action items and dashboard tiles.

The app tracks EQ (Expatriate Quota) positions and CERPACs as two separate registers. A CERPAC belongs to an
expat and may be linked to the EQ position that expat holds; a position with no linked CERPAC is vacant.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date

from . import rules as R
from .db import Cerpac, Database, EQPosition


def fmt(d: date | None) -> str:
    return d.strftime("%d-%b-%Y") if d else "—"


@dataclass
class EQRow:
    rec: EQPosition
    calc: R.EQComputed
    expat: str = ""      # holder(s) of the position, from the linked CERPAC records; blank = vacant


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
class ActionItem:
    source: str          # EQ | CERPAC
    position: str        # EQ position title (for a CERPAC: the position the expat holds)
    person: str
    expiry: date | None
    status: str
    trigger: str         # why it is flagged, with the trigger date
    next_step: str
    record_id: int
    page: str            # page key to open the record ("eq" or "cerpac")
    client_id: int | None = None

    @property
    def search(self) -> str:
        """Text that finds the record on its page."""
        return self.person if self.page == "cerpac" else self.position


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
        for c in cerpacs:
            if c.eq_id is not None:
                holders.setdefault(c.eq_id, []).append(c.expat or "(name not set)")
        self.eq_rows = []
        for p in self.db.eq_positions(self.client_id):
            expat = " / ".join(holders.get(p.id, []))
            self.eq_rows.append(EQRow(p, R.compute_eq(p.first_grant, p.fmi_approval, t, life, expat), expat))
        by_id = {r.rec.id: r for r in self.eq_rows}
        self.cerpac_rows = [CerpacRow(c, R.compute_cerpac(c.cerpac_expiry, t), by_id.get(c.eq_id))
                            for c in cerpacs]
        self.events = self._build_events()
        self._action_items: list[ActionItem] | None = None  # derived lists, built on first use after a reload
        self._tiles: list[Tile] | None = None

    @property
    def has_records(self) -> bool:
        return bool(self.eq_rows or self.cerpac_rows)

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
                            f"EQ expires {fmt(c.expiry)} in 7 months: {action}."),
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
        self._stamp_clients(ev)
        return sorted(ev)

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
                eq_item = (f"7-month notification reached on {fmt(c.eq_notification)}",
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
        self._stamp_clients(items)
        return sorted(items, key=lambda a: (a.expiry or date.max, a.source, a.position))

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
                 "7 months to EQ expiry reached", "EQ notification date (EQ expiry − 7 months) has passed; "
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
        ]

    def expiries_by_month(self, months: int = 24) -> list[tuple[str, int, int]]:
        """[(label, eq_expiries, cerpac_expiries)] for the next N months."""
        t = self.today
        buckets: list[tuple[int, int]] = []
        for i in range(months):
            m = t.month - 1 + i
            buckets.append((t.year + m // 12, m % 12 + 1))
        index = {b: i for i, b in enumerate(buckets)}
        eq_counts = [0] * months
        cp_counts = [0] * months
        for r in self.eq_rows:
            if r.calc.expiry and (k := index.get((r.calc.expiry.year, r.calc.expiry.month))) is not None:
                eq_counts[k] += 1
        for r in self.cerpac_rows:
            ce = r.rec.cerpac_expiry
            if ce and (k := index.get((ce.year, ce.month))) is not None:
                cp_counts[k] += 1
        return [(date(y, m, 1).strftime("%b %y"), eq_counts[i], cp_counts[i]) for i, (y, m) in enumerate(buckets)]
