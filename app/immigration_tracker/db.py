"""SQLite persistence. Only user inputs are stored; derived fields come from rules.py."""
from __future__ import annotations

import os
import re
import sqlite3
from dataclasses import dataclass, fields
from datetime import date, datetime
from pathlib import Path

from . import rules as R

SCHEMA_VERSION = 12
DEFAULT_CLIENT = "Default client"
RECORD_TABLES = ("eq_positions", "cerpacs", *(p.table for p in R.PERMIT_TYPES))  # tables of tracked records
_LABEL_COLUMN = {"eq_positions": "title", "cerpacs": "expat",
                 **{p.table: "expat" for p in R.PERMIT_TYPES}}  # how a record is named in messages and history
_CLIENT_TABLES = ("eq_positions", "quotas", "activity_log", "sent_alerts")

MIGRATIONS: dict[int, str] = {
    1: """
    CREATE TABLE quotas (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        sn INTEGER,
        title TEXT NOT NULL,
        first_grant TEXT,
        expiry TEXT,
        non_renewable_override TEXT,
        current_expat TEXT DEFAULT '',
        previous_incumbent TEXT DEFAULT '',
        category TEXT DEFAULT 'Standard',
        movement TEXT DEFAULT '',
        notes TEXT DEFAULT ''
    );
    CREATE TABLE eq_positions (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        sn INTEGER,
        title TEXT NOT NULL,
        first_grant TEXT,
        fmi_approval TEXT,
        expat TEXT DEFAULT '',
        cerpac_expiry TEXT,
        quota_id INTEGER REFERENCES quotas(id) ON DELETE SET NULL,
        notes TEXT DEFAULT ''
    );
    CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT);
    """,
    2: """
    CREATE TABLE recipients (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        email TEXT NOT NULL UNIQUE COLLATE NOCASE,
        name TEXT DEFAULT '',
        active INTEGER NOT NULL DEFAULT 1
    );
    CREATE TABLE sent_alerts (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        event_key TEXT NOT NULL,
        threshold INTEGER NOT NULL,
        kind TEXT,
        position TEXT,
        person TEXT,
        due_date TEXT,
        sent_at TEXT,
        recipients TEXT,
        UNIQUE(event_key, threshold)
    );
    """,
    3: "",  # settings-only upgrade, handled in _upgrade_settings
    4: """
    CREATE TABLE IF NOT EXISTS activity_log (
        log_id INTEGER PRIMARY KEY AUTOINCREMENT,
        at TEXT NOT NULL,
        action TEXT NOT NULL,
        item_type TEXT,
        item_id TEXT,
        field TEXT,
        old_value TEXT,
        new_value TEXT,
        detail TEXT,
        by_user TEXT
    );
    CREATE INDEX IF NOT EXISTS ix_log_item ON activity_log(item_type, item_id);
    CREATE INDEX IF NOT EXISTS ix_log_action ON activity_log(action);
    """,
    # v5: recipient roles (column added in _migrate so it is safe to re-run) and per-item action status.
    5: """
    CREATE TABLE IF NOT EXISTS matter_status (
        matter TEXT PRIMARY KEY,
        status TEXT NOT NULL,
        updated_at TEXT,
        updated_by TEXT
    );
    """,
    # v6: multi-client support with per-client users and dashboard
    6: """
    CREATE TABLE IF NOT EXISTS clients (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT NOT NULL UNIQUE,
        industry TEXT DEFAULT '',
        status TEXT NOT NULL DEFAULT 'active',
        created_at TEXT NOT NULL,
        archived_at TEXT
    );
    CREATE TABLE IF NOT EXISTS client_users (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        client_id INTEGER NOT NULL REFERENCES clients(id) ON DELETE CASCADE,
        email TEXT NOT NULL,
        name TEXT DEFAULT '',
        role TEXT NOT NULL,
        active INTEGER NOT NULL DEFAULT 1,
        created_at TEXT NOT NULL,
        UNIQUE(client_id, email)
    );
    CREATE INDEX IF NOT EXISTS ix_client_users_client ON client_users(client_id);
    CREATE TABLE IF NOT EXISTS client_settings (
        client_id INTEGER PRIMARY KEY REFERENCES clients(id) ON DELETE CASCADE,
        escalate_owner_days INTEGER DEFAULT 3,
        escalate_manager_days INTEGER DEFAULT 7,
        escalate_partner_days INTEGER DEFAULT 14,
        notify_enabled INTEGER DEFAULT 1,
        notify_thresholds TEXT DEFAULT '7,3,1'
    );
    """,
    7: "",  # every record belongs to a client: handled in _upgrade_clients_v7
    # v8 (Nov 2026): only EQ and CERPAC are tracked (EEPNL is a client, not a register). The old `quotas` table
    # and eq_positions.quota_id stay in the file, unused, so nothing is deleted; see _upgrade_tracking_v8.
    8: "",
    # v9 (Nov 2026): CERPACs get their own table (one row per expat, linked to the EQ position they hold).
    # Existing expat / CERPAC expiry values are copied out of eq_positions in _upgrade_cerpacs_v9; the old
    # eq_positions.expat / cerpac_expiry columns stay in the file, unused, so nothing is deleted.
    9: """
    CREATE TABLE IF NOT EXISTS cerpacs (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        sn INTEGER,
        expat TEXT NOT NULL DEFAULT '',
        eq_id INTEGER REFERENCES eq_positions(id) ON DELETE SET NULL,
        cerpac_expiry TEXT,
        notes TEXT DEFAULT '',
        client_id INTEGER REFERENCES clients(id)
    );
    CREATE INDEX IF NOT EXISTS ix_cerpacs_client ON cerpacs(client_id);
    CREATE INDEX IF NOT EXISTS ix_cerpacs_eq ON cerpacs(eq_id);
    """,
    # v10 (Nov 2026): Temporary Work Permits and business visas, one table each; EQ positions may expire the day
    # before the 2-year anniversary (column added in _upgrade_permits_v10 so it is safe to re-run).
    10: "".join(f"""
    CREATE TABLE IF NOT EXISTS {p.table} (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        sn INTEGER,
        expat TEXT NOT NULL DEFAULT '',
        approval_date TEXT,
        expiry TEXT,
        arrival TEXT,
        departed TEXT,
        notes TEXT DEFAULT '',
        client_id INTEGER REFERENCES clients(id)
    );
    CREATE INDEX IF NOT EXISTS ix_{p.table}_client ON {p.table}(client_id);
    """ for p in R.PERMIT_TYPES),
    # v11 (Nov 2026): shared tracker. The Action status each record had in the shared Excel workbook, and the items
    # (matter keys) it was applied to, so a status left over from before a renewal isn't carried to the new expiry.
    11: """
    CREATE TABLE IF NOT EXISTS shared_actions (
        client_id INTEGER NOT NULL,
        rkey TEXT NOT NULL,
        action TEXT NOT NULL,
        matters TEXT NOT NULL DEFAULT '',
        PRIMARY KEY (client_id, rkey)
    );
    """,
    # v12 (Dec 2026): the EQ notice moved from 7 to 12 months before EQ expiry (_upgrade_eq_notice_v12).
    12: "",
}

ROLES = ("Owner", "Manager", "Partner")
STATUS_NOT_STARTED, STATUS_IN_PROGRESS, STATUS_DONE = "Not started", "In progress", "Done"
ACTION_STATUSES = (STATUS_NOT_STARTED, STATUS_IN_PROGRESS, STATUS_DONE)

DEFAULT_NOTIFY_KINDS = ("EQ notification (12 months),CERPAC notification (4 months),CERPAC notification (1 month),"
                        "EQ expiry,CERPAC expiry," + ",".join(R.PERMIT_KINDS))

# Milestone names used before v3 -> current names (saved in the notify_kinds setting).
_RENAMED_KINDS = {
    "Lead time to blackout": "EQ blackout heads-up",
    "Renewal lead time": "EQ notification (12 months)",
    "EQ notification (7 months)": "EQ notification (12 months)",
    "System blackout": "EQ blackout starts",
    "CERPAC notification": "CERPAC notification (4 months)",
}

DEFAULT_SETTINGS = {
    # "quota_lifespan_years" keeps its original key name; it is the maximum EQ lifespan from first grant.
    "theme": "light", "alert_window_days": "90",
    # Headline cards on the dashboard in the All / EQ / CERPAC views (Data & Settings → Preferences).
    "dashboard_cards": "records,actions,due,vacant,health", "quota_lifespan_years": "4",
    "notify_enabled": "0", "notify_method": "outlook", "notify_thresholds": "7,3,1",
    "notify_kinds": DEFAULT_NOTIFY_KINDS,
    "smtp_host": "", "smtp_port": "587", "smtp_security": "starttls", "smtp_user": "",
    "smtp_password": "", "smtp_from": "", "notify_last_run": "", "notify_last_result": "",
    "escalate_enabled": "1", "escalate_owner_days": "3", "escalate_manager_days": "7", "escalate_partner_days": "14",
}


@dataclass
class Recipient:
    id: int | None
    email: str
    name: str = ""
    active: bool = True
    role: str = "Owner"


@dataclass
class EQPosition:
    id: int | None
    sn: int | None
    title: str
    first_grant: date | None
    fmi_approval: date | None
    notes: str = ""
    client_id: int | None = None
    day_before: bool | None = False  # expires the day before the 2-year anniversary (None: unknown, from a file)


@dataclass
class Permit:
    """One Temporary Work Permit or business visa (same fields, one table per type)."""
    id: int | None
    sn: int | None
    expat: str
    approval_date: date | None = None   # TWP approval date / visa issue date
    expiry: date | None = None
    arrival: date | None = None
    departed: date | None = None        # actual departure, recorded in the app
    notes: str = ""
    client_id: int | None = None

    @property
    def title(self) -> str:
        return self.expat


@dataclass
class Cerpac:
    """One expat's CERPAC, optionally linked to the EQ position the expat holds (eq_id)."""
    id: int | None
    sn: int | None
    expat: str
    eq_id: int | None = None
    cerpac_expiry: date | None = None
    notes: str = ""
    client_id: int | None = None

    @property
    def title(self) -> str:  # how the record is named in Activity History
        return self.expat


@dataclass
class Client:
    id: int | None
    name: str
    industry: str = ""
    status: str = "active"
    created_at: str = ""
    archived_at: str | None = None


@dataclass
class ClientUser:
    id: int | None
    client_id: int
    email: str
    name: str = ""
    role: str = "Manager"
    active: bool = True
    created_at: str = ""



_DATE_FIELDS = {"first_grant", "fmi_approval", "cerpac_expiry", "approval_date", "expiry", "arrival", "departed"}

# Human-readable field names for Activity History (shared with the re-import comparison).
FIELD_LABELS = {
    "sn": "S/N", "title": "title", "first_grant": "first grant", "fmi_approval": "FMI approval", "expat": "expat",
    "cerpac_expiry": "CERPAC expiry", "notes": "notes", "eq_id": "EQ position",
    "day_before": "EQ expires the day before", "approval_date": "approval / issue date", "expiry": "expiry date",
    "arrival": "arrival date", "departed": "actual departure",
}

# Activity History item types.
ITEM_EQ, ITEM_CERPAC, ITEM_MILESTONE, ITEM_CLIENT, ITEM_MEMBER = (
    "eq_position", "cerpac", "milestone", "client", "team_member")
ITEM_PERMIT = {p.source: p.page for p in R.PERMIT_TYPES}  # activity history type of a TWP / business visa


def show_value(v) -> str:
    """A stored value as shown in Activity History."""
    if v in (None, ""):
        return "(blank)"
    if isinstance(v, bool):
        return "Yes" if v else "No"
    return v.strftime("%d-%b-%Y") if hasattr(v, "strftime") else str(v)


def _to_db(value):
    if isinstance(value, bool):
        return int(value)
    return value.isoformat() if isinstance(value, date) else value


def _row_to(cls, row: sqlite3.Row):
    kwargs = {}
    keys = row.keys()
    for f in fields(cls):
        if f.name not in keys:
            continue
        v = row[f.name]
        if f.name in _DATE_FIELDS and v:
            v = date.fromisoformat(v)
        elif f.name in _DATE_FIELDS:
            v = None
        elif f.name == "day_before":
            v = bool(v)
        elif v is None and f.type == "str":
            v = ""
        kwargs[f.name] = v
    return cls(**kwargs)


def _matter_client(key: str) -> int | None:
    """Client id from a 'C<id>|…' reminder/status key (keys from before clients have none)."""
    m = re.match(r"(?:ESC\|)?C(\d+)\|", key)
    return int(m.group(1)) if m else None


def default_db_path() -> Path:
    if os.environ.get("IMMIGRATION_TRACKER_DB"):
        return Path(os.environ["IMMIGRATION_TRACKER_DB"])
    base = Path(os.environ.get("APPDATA") or Path.home()) / "ImmigrationTracker"
    base.mkdir(parents=True, exist_ok=True)
    return base / "tracker.db"


class DatabaseBusy(Exception):
    """The data file is locked by another program (or another copy of the app); nothing was changed."""


class Database:
    def __init__(self, path: Path | str | None = None, timeout: float = 15):
        self.path = str(path or default_db_path())
        self.timeout = timeout
        self.recovered_from: Path | None = None
        self.conn: sqlite3.Connection | None = None
        try:
            self._connect()
        except sqlite3.OperationalError as exc:
            # Locked / no permission: the file is fine, so never set it aside as "damaged".
            if self.conn is not None:
                self.conn.close()
            raise DatabaseBusy(str(exc)) from exc
        except sqlite3.DatabaseError:
            # Damaged database file: set it aside and start fresh rather than refusing to open.
            if self.conn is not None:
                self.conn.close()
            damaged = Path(self.path).with_name(f"tracker-damaged-{datetime.now():%Y%m%d-%H%M%S}.db")
            Path(self.path).replace(damaged)
            self.recovered_from = damaged
            self._connect()

    def close(self) -> None:
        if self.conn is not None:
            self.conn.close()

    def _connect(self) -> None:
        self.conn = sqlite3.connect(self.path, timeout=self.timeout)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys = ON")
        self._migrate()

    def _migrate(self) -> None:
        current = self.conn.execute("PRAGMA user_version").fetchone()[0]
        for version in range(current + 1, SCHEMA_VERSION + 1):
            with self.conn:
                if MIGRATIONS[version]:
                    self.conn.executescript(MIGRATIONS[version])
                if version == 3 and current >= 1:
                    self._upgrade_settings_v3()
                if version == 5:
                    cols = {r[1] for r in self.conn.execute("PRAGMA table_info(recipients)")}
                    if "role" not in cols:
                        self.conn.execute("ALTER TABLE recipients ADD COLUMN role TEXT NOT NULL DEFAULT 'Owner'")
                    # Emails sent before escalation existed only count from today, so the first run after the
                    # upgrade doesn't escalate weeks-old notices straight to partners.
                    self.conn.execute("INSERT OR REPLACE INTO settings(key, value) VALUES ('escalate_since', ?)",
                                      (date.today().isoformat(),))
                if version == 7:
                    self._upgrade_clients_v7()
                if version == 8:
                    self._upgrade_tracking_v8()
                if version == 9:
                    self._upgrade_cerpacs_v9()
                if version == 10:
                    self._upgrade_permits_v10(existing=current >= 1)
                if version == 12 and current >= 1:
                    self._upgrade_eq_notice_v12()
                self.conn.execute(f"PRAGMA user_version = {version}")
        with self.conn:
            for k, v in DEFAULT_SETTINGS.items():
                self.conn.execute("INSERT OR IGNORE INTO settings(key, value) VALUES (?, ?)", (k, v))

    def _upgrade_clients_v7(self) -> None:
        """Add client_id to the data tables and move everything recorded so far into 'Default client'
        (records, reminder history, action statuses, activity, and the old global recipients as its team)."""
        for table in _CLIENT_TABLES:
            cols = {r[1] for r in self.conn.execute(f"PRAGMA table_info({table})")}
            if "client_id" not in cols:
                self.conn.execute(f"ALTER TABLE {table} ADD COLUMN client_id INTEGER REFERENCES clients(id)")
            self.conn.execute(f"CREATE INDEX IF NOT EXISTS ix_{table}_client ON {table}(client_id)")
        has_data = any(self.conn.execute(f"SELECT 1 FROM {t} LIMIT 1").fetchone()
                       for t in ("eq_positions", "quotas", "recipients", "sent_alerts", "matter_status"))
        if not has_data:
            return
        cid = self._ensure_client(DEFAULT_CLIENT)
        for table in _CLIENT_TABLES:
            self.conn.execute(f"UPDATE {table} SET client_id = ? WHERE client_id IS NULL", (cid,))
        # Reminder and status keys gain the client prefix (see notifications.client_prefix) so nothing is resent.
        prefix = f"C{cid}|"
        self.conn.execute("UPDATE sent_alerts SET event_key = CASE WHEN event_key LIKE 'ESC|%' "
                          "THEN 'ESC|' || ? || substr(event_key, 5) ELSE ? || event_key END", (prefix, prefix))
        self.conn.execute("UPDATE matter_status SET matter = ? || matter", (prefix,))
        self.conn.execute("INSERT OR IGNORE INTO client_users(client_id, email, name, role, active, created_at) "
                          "SELECT ?, email, COALESCE(name, ''), COALESCE(role, 'Owner'), active, ? FROM recipients",
                          (cid, datetime.now().isoformat(timespec="seconds")))
        # Open the app on the client that now holds the existing data.
        self.conn.execute("INSERT OR REPLACE INTO settings(key, value) VALUES ('current_client', ?)", (str(cid),))

    def _ensure_client(self, name: str) -> int:
        row = self.conn.execute("SELECT id FROM clients WHERE name = ?", (name,)).fetchone()
        if row:
            self.conn.execute("UPDATE clients SET status = 'active', archived_at = NULL WHERE id = ?", (row[0],))
            return row[0]
        return self.conn.execute("INSERT INTO clients(name, industry, status, created_at) VALUES (?, '', 'active', ?)",
                                 (name, datetime.now().isoformat(timespec="seconds"))).lastrowid

    def default_client_id(self) -> int:
        """The first active client (created if there is none); used when a record arrives without a client."""
        row = self.conn.execute("SELECT id FROM clients WHERE status = 'active' ORDER BY id LIMIT 1").fetchone()
        if row:
            return row[0]
        with self.conn:
            return self._ensure_client(DEFAULT_CLIENT)

    @staticmethod
    def _scope(client_id: int | None, column: str = "client_id") -> tuple[str, tuple]:
        """SQL filter: one client, or (None) every active client."""
        if client_id is None:
            return f"{column} IN (SELECT id FROM clients WHERE status = 'active')", ()
        return f"{column} = ?", (client_id,)

    def _upgrade_tracking_v8(self) -> None:
        """Stop sending EEPNL quota reminders: drop those milestones from the saved email selection."""
        row = self.conn.execute("SELECT value FROM settings WHERE key = 'notify_kinds'").fetchone()
        if row is None:
            return
        kept = [k for k in (row[0] or "").split(",") if k.strip() and not k.strip().startswith(("EEPNL", "Quota"))
                and k.strip() != "6-year lifespan ends"]
        self.conn.execute("UPDATE settings SET value = ? WHERE key = 'notify_kinds'", (",".join(kept),))

    def _upgrade_cerpacs_v9(self) -> None:
        """Copy each EQ position's expat and CERPAC expiry into its own CERPAC record, linked to that position.
        Vacant positions (blank or 'Vacant', with no CERPAC date) get no CERPAC record."""
        cols = {r[1] for r in self.conn.execute("PRAGMA table_info(eq_positions)")}
        if not {"expat", "cerpac_expiry"} <= cols:
            return
        self.conn.execute(
            "INSERT INTO cerpacs(sn, expat, eq_id, cerpac_expiry, notes, client_id) "
            "SELECT sn, CASE WHEN LOWER(TRIM(COALESCE(expat, ''))) = 'vacant' THEN '' ELSE TRIM(COALESCE(expat, '')) END,"
            " id, cerpac_expiry, '', client_id FROM eq_positions "
            "WHERE (TRIM(COALESCE(expat, '')) <> '' AND LOWER(TRIM(expat)) <> 'vacant') "
            "OR COALESCE(cerpac_expiry, '') <> '' ORDER BY client_id, sn, id")
        n = self.conn.execute("SELECT COUNT(*) FROM cerpacs").fetchone()[0]
        if n:
            self._log("Upgraded", detail=f"{n} CERPAC record(s) moved to their own CERPAC table, each linked to its "
                      "EQ position")

    def _upgrade_permits_v10(self, existing: bool) -> None:
        """Add the EQ day-before flag and switch on the TWP / business visa reminders in the saved selection."""
        cols = {r[1] for r in self.conn.execute("PRAGMA table_info(eq_positions)")}
        if "day_before" not in cols:
            self.conn.execute("ALTER TABLE eq_positions ADD COLUMN day_before INTEGER NOT NULL DEFAULT 0")
        row = self.conn.execute("SELECT value FROM settings WHERE key = 'notify_kinds'").fetchone()
        if existing and row is not None:
            kinds = [k.strip() for k in (row[0] or "").split(",") if k.strip()]
            kinds += [k for k in R.PERMIT_KINDS if k not in kinds]
            self.conn.execute("UPDATE settings SET value = ? WHERE key = 'notify_kinds'", (",".join(kinds),))

    def _upgrade_eq_notice_v12(self) -> None:
        """EQ notice: 7 -> 12 months. Renames the milestone in the saved selection, and moves each 7-month notice
        already emailed onto the 12-month notice of the same EQ expiry, so it is not emailed a second time and its
        escalation keeps counting from the day it was sent."""
        old, new = R.EV_EQ_NOTIFY_OLD, R.EV_EQ_NOTIFY
        row = self.conn.execute("SELECT value FROM settings WHERE key = 'notify_kinds'").fetchone()
        if row is not None:
            kinds = [new if k.strip() == old else k.strip() for k in (row[0] or "").split(",") if k.strip()]
            self.conn.execute("UPDATE settings SET value = ? WHERE key = 'notify_kinds'", (",".join(kinds),))
        rows = self.conn.execute("SELECT id, event_key, due_date FROM sent_alerts WHERE kind = ?", (old,)).fetchall()
        for rid, key, due in rows:
            head, sep, tail = key.rpartition(f"|{old}|")
            try:
                when = date.fromisoformat(tail if sep else due)
            except (TypeError, ValueError):
                continue
            expiry = R.add_months(when, R.EQ_NOTIFY_MONTHS_OLD)
            new_when = R.add_months(expiry, -R.EQ_NOTIFY_MONTHS)
            new_key = f"{head}|{new}|{new_when.isoformat()}" if sep else key
            self.conn.execute("UPDATE OR IGNORE sent_alerts SET event_key = ?, kind = ?, due_date = ? WHERE id = ?",
                              (new_key, new, new_when.isoformat(), rid))

    def _upgrade_settings_v3(self) -> None:
        """Rename saved milestone selections and switch on the notices agreed on 11 Nov 2026."""
        row = self.conn.execute("SELECT value FROM settings WHERE key = 'notify_kinds'").fetchone()
        if row is None:
            return
        kinds = [_RENAMED_KINDS.get(k.strip(), k.strip()) for k in (row[0] or "").split(",") if k.strip()]
        for k in DEFAULT_NOTIFY_KINDS.split(","):
            if k not in kinds and "notification" in k:
                kinds.append(k)
        self.conn.execute("UPDATE settings SET value = ? WHERE key = 'notify_kinds'", (",".join(kinds),))

    # settings
    def get_setting(self, key: str) -> str:
        row = self.conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else DEFAULT_SETTINGS.get(key, "")

    def set_setting(self, key: str, value: str) -> None:
        with self.conn:
            self.conn.execute("INSERT OR REPLACE INTO settings(key, value) VALUES (?, ?)", (key, value))

    # generic CRUD
    def _insert(self, table: str, obj) -> int:
        """Insert without committing (caller owns the transaction)."""
        cols = [f.name for f in fields(obj) if f.name != "id"]
        cur = self.conn.execute(
            f"INSERT INTO {table} ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",
            [_to_db(bool(getattr(obj, c)) if c == "day_before" else getattr(obj, c)) for c in cols])
        obj.id = cur.lastrowid
        return obj.id

    def _get(self, table: str, cls, rid: int):
        row = self.conn.execute(f"SELECT * FROM {table} WHERE id = ?", (rid,)).fetchone()
        return _row_to(cls, row) if row else None

    def _save(self, table: str, obj, item_type: str | None = None) -> int:
        """Insert or update one record; with `item_type`, the addition or each changed field is logged
        in the same transaction."""
        cols = [f.name for f in fields(obj) if f.name != "id"]
        values = [_to_db(getattr(obj, c)) for c in cols]
        old = self._get(table, type(obj), obj.id) if obj.id is not None and item_type else None
        with self.conn:
            if obj.id is None:
                self._insert(table, obj)
                if item_type:
                    self._log("Added", item_type, obj.title, client_id=obj.client_id)
            else:
                self.conn.execute(
                    f"UPDATE {table} SET {', '.join(c + ' = ?' for c in cols)} WHERE id = ?", [*values, obj.id])
                if old is not None:
                    for name in cols:
                        before, after = getattr(old, name), getattr(obj, name)
                        if name != "client_id" and (before or None) != (after or None):
                            self._log("Edited", item_type, obj.title, FIELD_LABELS.get(name, name),
                                      self.show_field(name, before), self.show_field(name, after),
                                      client_id=obj.client_id)
        return obj.id

    def show_field(self, name: str, value) -> str:
        """A stored value as shown in Activity History; an EQ link shows the position title, not its id."""
        if name == "eq_id":
            if not value:
                return "(none)"
            row = self.conn.execute("SELECT title FROM eq_positions WHERE id = ?", (value,)).fetchone()
            return row[0] if row else f"#{value}"
        return show_value(value)

    def _delete(self, table: str, ids: list[int], item_type: str | None = None) -> None:
        label = _LABEL_COLUMN.get(table, "title")
        with self.conn:
            if item_type:
                for rid, title, cid in self.conn.execute(
                        f"SELECT id, {label}, client_id FROM {table} WHERE id IN ({','.join('?' * len(ids))})",
                        ids).fetchall():
                    self._log("Deleted", item_type, title, client_id=cid)
            self.conn.executemany(f"DELETE FROM {table} WHERE id = ?", [(i,) for i in ids])

    def eq_positions(self, client_id: int | None = None) -> list[EQPosition]:
        where, args = self._scope(client_id)
        rows = self.conn.execute(f"SELECT * FROM eq_positions WHERE {where} ORDER BY sn, id", args).fetchall()
        return [_row_to(EQPosition, r) for r in rows]

    def has_records(self, client_id: int | None = None) -> bool:
        where, args = self._scope(client_id)
        return any(self.conn.execute(f"SELECT 1 FROM {t} WHERE {where} LIMIT 1", args).fetchone()
                   for t in RECORD_TABLES)

    def save_eq(self, p: EQPosition) -> int:
        if p.client_id is None:
            p.client_id = self.default_client_id()
        return self._save("eq_positions", p, ITEM_EQ)

    def delete_eq(self, ids: list[int]) -> None:
        """CERPACs on these positions are kept (the expat still holds a CERPAC) and show 'No EQ position'."""
        self._delete("eq_positions", ids, ITEM_EQ)

    def cerpacs(self, client_id: int | None = None) -> list[Cerpac]:
        where, args = self._scope(client_id)
        rows = self.conn.execute(f"SELECT * FROM cerpacs WHERE {where} ORDER BY sn, id", args).fetchall()
        return [_row_to(Cerpac, r) for r in rows]

    def save_cerpac(self, c: Cerpac) -> int:
        if c.client_id is None:
            c.client_id = self.default_client_id()
        return self._save("cerpacs", c, ITEM_CERPAC)

    def delete_cerpac(self, ids: list[int]) -> None:
        self._delete("cerpacs", ids, ITEM_CERPAC)

    def permits(self, source: str, client_id: int | None = None) -> list[Permit]:
        where, args = self._scope(client_id)
        rows = self.conn.execute(f"SELECT * FROM {R.PERMITS[source].table} WHERE {where} ORDER BY sn, id",
                                 args).fetchall()
        return [_row_to(Permit, r) for r in rows]

    def save_permit(self, source: str, p: Permit) -> int:
        if p.client_id is None:
            p.client_id = self.default_client_id()
        return self._save(R.PERMITS[source].table, p, ITEM_PERMIT[source])

    def delete_permits(self, source: str, ids: list[int]) -> None:
        self._delete(R.PERMITS[source].table, ids, ITEM_PERMIT[source])

    def set_departed(self, source: str, ids: list[int], when: date) -> None:
        """Record the actual departure on several records at once."""
        table = R.PERMITS[source].table
        with self.conn:
            for rid in ids:
                rec = self._get(table, Permit, rid)
                if rec is None or rec.departed == when:
                    continue
                self._log("Edited", ITEM_PERMIT[source], rec.expat, FIELD_LABELS["departed"],
                          show_value(rec.departed), show_value(when), client_id=rec.client_id)
                self.conn.execute(f"UPDATE {table} SET departed = ? WHERE id = ?", (when.isoformat(), rid))

    def set_fmi_approval(self, ids: list[int], approval: date) -> None:
        with self.conn:
            for rid, title, old, cid in self.conn.execute(
                    f"SELECT id, title, fmi_approval, client_id FROM eq_positions "
                    f"WHERE id IN ({','.join('?' * len(ids))})", ids).fetchall():
                if old != approval.isoformat():
                    self._log("Edited", ITEM_EQ, title, FIELD_LABELS["fmi_approval"],
                              show_value(date.fromisoformat(old) if old else None), show_value(approval),
                              "Bulk FMI approval update", client_id=cid)
            self.conn.executemany("UPDATE eq_positions SET fmi_approval = ? WHERE id = ?",
                                  [(approval.isoformat(), i) for i in ids])

    def sn_taken(self, table: str, sn: int, client_id: int | None, exclude_id: int | None = None) -> str | None:
        """Title of another record of the same client already using this S/N, if any."""
        if table not in RECORD_TABLES:
            raise ValueError(table)
        row = self.conn.execute(f"SELECT {_LABEL_COLUMN[table]} FROM {table} "
                                "WHERE sn = ? AND client_id IS ? AND id IS NOT ?",
                                (sn, client_id, exclude_id)).fetchone()
        return row[0] if row else None

    def next_sn(self, table: str, client_id: int | None = None) -> int:
        if table not in RECORD_TABLES:
            raise ValueError(table)
        where, args = self._scope(client_id)
        return (self.conn.execute(f"SELECT COALESCE(MAX(sn), 0) FROM {table} WHERE {where}", args).fetchone()[0]) + 1

    # notification recipients
    def recipients(self, active_only: bool = False, role: str | None = None) -> list[Recipient]:
        sql = "SELECT * FROM recipients WHERE 1=1" + (" AND active = 1" if active_only else "")
        args: tuple = ()
        if role:
            sql, args = sql + " AND role = ?", (role,)
        return [Recipient(r["id"], r["email"], r["name"] or "", bool(r["active"]), r["role"] or "Owner")
                for r in self.conn.execute(sql + " ORDER BY role, email", args).fetchall()]

    def add_recipient(self, email: str, name: str = "", role: str = "Owner") -> None:
        with self.conn:
            self.conn.execute("INSERT INTO recipients(email, name, active, role) VALUES (?, ?, 1, ?)",
                              (email, name, role))

    def set_recipient_role(self, rid: int, role: str) -> None:
        with self.conn:
            self.conn.execute("UPDATE recipients SET role = ? WHERE id = ?", (role, rid))

    # action status per item (one expiry of one position/expat); drives escalation
    def matter_statuses(self) -> dict[str, str]:
        return {r[0]: r[1] for r in self.conn.execute("SELECT matter, status FROM matter_status")}

    def shared_actions(self, client_id: int) -> dict[str, tuple[str, set[str]]]:
        """Shared tracker: record key -> (Action status in the workbook, the items it was applied to)."""
        rows = self.conn.execute("SELECT rkey, action, matters FROM shared_actions WHERE client_id = ?", (client_id,))
        return {r[0]: (r[1], {m for m in r[2].split("\n") if m}) for r in rows}

    def set_shared_actions(self, client_id: int, actions: dict[str, tuple[str, set[str]]]) -> None:
        with self.conn:
            self.conn.execute("DELETE FROM shared_actions WHERE client_id = ?", (client_id,))
            self.conn.executemany("INSERT INTO shared_actions(client_id, rkey, action, matters) VALUES (?, ?, ?, ?)",
                                  [(client_id, k, a, "\n".join(sorted(m))) for k, (a, m) in actions.items()])

    def set_matter_status(self, matter: str, status: str, label: str = "", by: str | None = None) -> None:
        row = self.conn.execute("SELECT status FROM matter_status WHERE matter = ?", (matter,)).fetchone()
        old = row[0] if row else STATUS_NOT_STARTED
        if old == status:
            return
        with self.conn:
            if status == STATUS_NOT_STARTED:
                self.conn.execute("DELETE FROM matter_status WHERE matter = ?", (matter,))
            else:
                self.conn.execute("INSERT OR REPLACE INTO matter_status(matter, status, updated_at, updated_by) "
                                  "VALUES (?, ?, ?, ?)",
                                  (matter, status, datetime.now().isoformat(timespec="seconds"),
                                   by or os.environ.get("USERNAME")))
            self._log("Status changed", "milestone", label or matter, "action status", old, status,
                      client_id=_matter_client(matter))

    def set_recipient_active(self, rid: int, active: bool) -> None:
        with self.conn:
            self.conn.execute("UPDATE recipients SET active = ? WHERE id = ?", (int(active), rid))

    def delete_recipients(self, ids: list[int]) -> None:
        self._delete("recipients", ids)

    # clients and client users
    def clients(self, active_only: bool = True) -> list[Client]:
        """Get all clients, optionally filtered to active only."""
        sql = "SELECT * FROM clients"
        if active_only:
            sql += " WHERE status = 'active'"
        sql += " ORDER BY name"
        rows = self.conn.execute(sql).fetchall()
        return [_row_to(Client, r) for r in rows]

    def get_client(self, client_id: int) -> Client | None:
        """Get a client by ID."""
        row = self.conn.execute("SELECT * FROM clients WHERE id = ?", (client_id,)).fetchone()
        return _row_to(Client, row) if row else None

    def add_client(self, name: str, industry: str = "") -> int:
        """Add a new client."""
        with self.conn:
            cur = self.conn.execute(
                "INSERT INTO clients(name, industry, status, created_at) VALUES (?, ?, 'active', ?)",
                (name, industry, datetime.now().isoformat(timespec="seconds"))
            )
            self._log("Added", ITEM_CLIENT, name, detail=industry or None, client_id=cur.lastrowid)
            return cur.lastrowid

    def update_client(self, client_id: int, name: str, industry: str) -> None:
        """Update client details."""
        old = self.get_client(client_id)
        with self.conn:
            self.conn.execute(
                "UPDATE clients SET name = ?, industry = ? WHERE id = ?",
                (name, industry, client_id)
            )
            if old:
                for label, before, after in (("name", old.name, name), ("industry", old.industry, industry)):
                    if (before or "") != (after or ""):
                        self._log("Edited", ITEM_CLIENT, name, label, show_value(before), show_value(after),
                                  client_id=client_id)

    def archive_client(self, client_id: int) -> None:
        """Archive a client: hidden everywhere (records, reminders) until it is restored."""
        with self.conn:
            self.conn.execute(
                "UPDATE clients SET status = 'archived', archived_at = ? WHERE id = ?",
                (datetime.now().isoformat(timespec="seconds"), client_id)
            )
            name = self.conn.execute("SELECT name FROM clients WHERE id = ?", (client_id,)).fetchone()
            self._log("Archived", ITEM_CLIENT, name[0] if name else str(client_id), client_id=client_id)

    def unarchive_client(self, client_id: int) -> None:
        """Bring an archived client (with all its records and team) back."""
        with self.conn:
            self.conn.execute("UPDATE clients SET status = 'active', archived_at = NULL WHERE id = ?", (client_id,))
            name = self.conn.execute("SELECT name FROM clients WHERE id = ?", (client_id,)).fetchone()
            self._log("Restored", ITEM_CLIENT, name[0] if name else str(client_id), client_id=client_id)

    def archived_clients(self) -> list[Client]:
        rows = self.conn.execute("SELECT * FROM clients WHERE status = 'archived' ORDER BY name").fetchall()
        return [_row_to(Client, r) for r in rows]

    def client_users(self, client_id: int, active_only: bool = True) -> list[ClientUser]:
        """Get users for a specific client."""
        sql = "SELECT * FROM client_users WHERE client_id = ?"
        args: tuple = (client_id,)
        if active_only:
            sql += " AND active = 1"
        sql += " ORDER BY role, email"
        rows = self.conn.execute(sql, args).fetchall()
        return [_row_to(ClientUser, r) for r in rows]

    def add_client_user(self, client_id: int, email: str, name: str, role: str) -> int:
        """Add a user to a client."""
        with self.conn:
            cur = self.conn.execute(
                "INSERT INTO client_users(client_id, email, name, role, active, created_at) "
                "VALUES (?, ?, ?, ?, 1, ?)",
                (client_id, email, name, role, datetime.now().isoformat(timespec="seconds"))
            )
            self._log("Added", ITEM_MEMBER, email, "role", None, role, name or None, client_id=client_id)
            return cur.lastrowid

    def _client_user(self, user_id: int) -> ClientUser | None:
        row = self.conn.execute("SELECT * FROM client_users WHERE id = ?", (user_id,)).fetchone()
        return _row_to(ClientUser, row) if row else None

    def update_client_user(self, user_id: int, role: str, name: str = "", active: bool = True) -> None:
        """Update client user role and status."""
        old = self._client_user(user_id)
        with self.conn:
            self.conn.execute(
                "UPDATE client_users SET role = ?, name = ?, active = ? WHERE id = ?",
                (role, name, int(active), user_id)
            )
            if old:
                for label, before, after in (("role", old.role, role), ("name", old.name, name),
                                             ("status", "Active" if old.active else "Paused",
                                              "Active" if active else "Paused")):
                    if (before or "") != (after or ""):
                        self._log("Edited", ITEM_MEMBER, old.email, label, show_value(before), show_value(after),
                                  client_id=old.client_id)

    def delete_client_user(self, user_id: int) -> None:
        """Delete a client user."""
        old = self._client_user(user_id)
        with self.conn:
            self.conn.execute("DELETE FROM client_users WHERE id = ?", (user_id,))
            if old:
                self._log("Removed", ITEM_MEMBER, old.email, "role", old.role, None, old.name or None,
                          client_id=old.client_id)

    def client_settings(self, client_id: int) -> dict[str, int | str]:
        """Get client-specific reminder settings."""
        row = self.conn.execute("SELECT * FROM client_settings WHERE client_id = ?", (client_id,)).fetchone()
        if not row:
            return {
                "escalate_owner_days": 3,
                "escalate_manager_days": 7,
                "escalate_partner_days": 14,
                "notify_enabled": 1,
                "notify_thresholds": "7,3,1",
            }
        return dict(row)

    def set_client_settings(self, client_id: int, settings: dict[str, int | str]) -> None:
        """Update client-specific reminder settings."""
        with self.conn:
            self.conn.execute(
                "INSERT OR REPLACE INTO client_settings "
                "(client_id, escalate_owner_days, escalate_manager_days, escalate_partner_days, "
                "notify_enabled, notify_thresholds) VALUES (?, ?, ?, ?, ?, ?)",
                (client_id, settings.get("escalate_owner_days", 3),
                 settings.get("escalate_manager_days", 7),
                 settings.get("escalate_partner_days", 14),
                 settings.get("notify_enabled", 1),
                 settings.get("notify_thresholds", "7,3,1"))
            )

    # sent alert log (dedupes reminders per milestone and threshold)
    def sent_alert_keys(self) -> set[tuple[str, int]]:
        return {(r[0], r[1]) for r in self.conn.execute("SELECT event_key, threshold FROM sent_alerts")}

    def claim_alerts(self, rows: list[dict]) -> list[dict]:
        """Atomically reserve alerts; returns only the rows not already claimed by another run."""
        claimed = []
        with self.conn:
            for r in rows:
                cur = self.conn.execute(
                    "INSERT OR IGNORE INTO sent_alerts(event_key, threshold, kind, position, person, due_date, "
                    "sent_at, recipients, client_id) VALUES (:event_key, :threshold, :kind, :position, :person, "
                    ":due_date, :sent_at, :recipients, :client_id)", {"client_id": None, **r})
                if cur.rowcount:
                    claimed.append(r)
        return claimed

    def release_alerts(self, rows: list[dict]) -> None:
        with self.conn:
            self.conn.executemany("DELETE FROM sent_alerts WHERE event_key = ? AND threshold = ?",
                                  [(r["event_key"], r["threshold"]) for r in rows])

    def sent_alerts(self, limit: int = 500, client_id: int | None = None) -> list[sqlite3.Row]:
        where, args = ("1=1", ()) if client_id is None else ("client_id = ?", (client_id,))
        return self.conn.execute(f"SELECT * FROM sent_alerts WHERE {where} ORDER BY sent_at DESC, id DESC LIMIT ?",
                                 (*args, limit)).fetchall()

    def sent_alert_times(self) -> list[tuple[str, int, str]]:
        return [(r[0], r[1], r[2]) for r in self.conn.execute(
            "SELECT event_key, threshold, sent_at FROM sent_alerts WHERE sent_at IS NOT NULL")]

    def replace_all(self, positions: list[EQPosition], client_id: int | None = None,
                    cerpacs: list[tuple[int | None, Cerpac]] = (),
                    permits: dict[str, list[Permit]] | None = None) -> None:
        """Replace one client's records (first-run Excel import) in a single transaction. Only the permit
        registers present in `permits` are replaced.
        `cerpacs` pairs each CERPAC with the index in `positions` of the EQ position it sits on (or None)."""
        cid = client_id if client_id is not None else self.default_client_id()
        with self.conn:
            self.conn.execute("DELETE FROM cerpacs WHERE client_id = ?", (cid,))
            self.conn.execute("DELETE FROM eq_positions WHERE client_id = ?", (cid,))
            for p in positions:
                p.id, p.client_id = None, cid
                self._insert("eq_positions", p)
            for index, c in cerpacs:
                c.id, c.client_id = None, cid
                c.eq_id = positions[index].id if index is not None else None
                self._insert("cerpacs", c)
            for source, recs in (permits or {}).items():
                table = R.PERMITS[source].table
                self.conn.execute(f"DELETE FROM {table} WHERE client_id = ?", (cid,))
                for rec in recs:
                    rec.id, rec.client_id = None, cid
                    self._insert(table, rec)
            extra = "".join(f", {len(recs)} {R.PERMITS[s].plural}" for s, recs in (permits or {}).items())
            self._log("Workbook imported", detail=f"{len(positions)} EQ positions and {len(cerpacs)} CERPACs{extra} loaded "
                      "(replacing this client's records)", client_id=cid)

    # backups
    @property
    def backup_dir(self) -> Path:
        return Path(self.path).with_name("backups")

    BACKUPS_KEPT = 20

    def backup(self, reason: str = "manual", keep: int = BACKUPS_KEPT) -> Path:
        self.backup_dir.mkdir(parents=True, exist_ok=True)
        target = self.backup_dir / f"tracker-{datetime.now():%Y%m%d-%H%M%S}-{reason}.db"
        dest = sqlite3.connect(target)
        try:
            self.conn.backup(dest)
        finally:
            dest.close()
        for old in self.backups()[keep:]:
            old.unlink(missing_ok=True)
        return target

    def backup_if_due(self, reason: str = "daily") -> Path | None:
        """One automatic backup per day (taken at start-up), only once there are records to protect."""
        stamp = f"tracker-{datetime.now():%Y%m%d}-"
        if any(p.name.startswith(stamp) and p.stem.endswith(f"-{reason}") for p in self.backups()):
            return None
        if not self.has_records():
            return None
        return self.backup(reason)

    def backups(self) -> list[Path]:
        if not self.backup_dir.exists():
            return []
        return sorted(self.backup_dir.glob("tracker-*.db"), reverse=True)

    def restore(self, source: Path) -> None:
        src = sqlite3.connect(source)
        try:
            try:
                ok = src.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
                has_tables = src.execute(
                    "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'eq_positions'").fetchone()
            except sqlite3.DatabaseError as exc:
                raise sqlite3.DatabaseError("the backup file is not a tracker backup or is damaged") from exc
            if not ok or not has_tables:
                raise sqlite3.DatabaseError("the backup file is not a tracker backup or is damaged")
            src.backup(self.conn)
        finally:
            src.close()
        self._migrate()
        self.log_activity("Restored from backup", detail=Path(source).name)

    # activity logging
    def _log(self, action: str, item_type: str = None, item_id: str = None, field: str = None,
             old_value: str = None, new_value: str = None, detail: str = None, by_user: str = None,
             client_id: int | None = None) -> None:
        """Insert a log row without committing (caller owns the transaction)."""
        self.conn.execute(
            "INSERT INTO activity_log(at, action, item_type, item_id, field, old_value, new_value, detail, by_user, "
            "client_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (datetime.now().isoformat(), action, item_type, item_id, field, old_value, new_value, detail,
             by_user or os.environ.get("USERNAME"), client_id))

    def log_activity(self, action: str, item_type: str = None, item_id: str = None, field: str = None,
                     old_value: str = None, new_value: str = None, detail: str = None, by_user: str = None,
                     client_id: int | None = None) -> None:
        """Log an activity entry."""
        with self.conn:
            self._log(action, item_type, item_id, field, old_value, new_value, detail, by_user, client_id)

    def activity_logs(self, search: str = "", item_type: str = "", limit: int = 2000,
                      client_id: int | None = None) -> list[sqlite3.Row]:
        """Activity entries, newest first; with a client, that client's entries plus app-wide ones."""
        query = "SELECT * FROM activity_log WHERE 1=1"
        params = []
        if client_id is not None:
            query += " AND (client_id = ? OR client_id IS NULL)"
            params.append(client_id)
        if item_type:
            types = [t for t in item_type.split(",") if t]
            query += f" AND item_type IN ({','.join('?' * len(types))})"
            params.extend(types)
        if search:
            cols = ("item_id", "field", "old_value", "new_value", "detail", "action", "by_user")
            query += " AND (" + " OR ".join(f"{c} LIKE ?" for c in cols) + ")"
            params.extend([f"%{search}%"] * len(cols))
        query += " ORDER BY at DESC, log_id DESC LIMIT ?"
        params.append(limit)
        return self.conn.execute(query, params).fetchall()
