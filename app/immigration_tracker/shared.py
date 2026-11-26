"""Shared tracker: one Excel workbook in a shared OneDrive folder is a client's single source of truth.

Everyone edits the workbook in Excel (desktop or browser). Excel's co-authoring merges simultaneous edits, OneDrive
keeps the version history, and OneDrive sharing decides who can edit and who can only view. The app never writes to
the workbook: every laptop reads its OneDrive-synced copy and mirrors it into the local database (records added,
changed and removed), so the dashboard, milestones and reminders always show what the workbook says.

- Action status (Not started / In progress / Done) is typed in the workbook and drives escalation. A status is tied to
  the expiry it was set for: when a renewal brings a new expiry date but the cell still says "Done", the new expiry
  starts as Not started (so its reminders are never silenced by an old status) until the cell is changed.
- Reminder emails for a shared client are sent by one laptop only: the one named in the "reminder sender" text file
  next to the workbook. Every other laptop leaves that client's reminders alone, so nothing is sent twice.
- If a sync would remove more than half of a client's records (e.g. rows deleted by mistake), it is held until someone
  confirms it in Data & Settings.
"""
from __future__ import annotations

import logging
import os
import platform
import shutil
import tempfile
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path

from . import rules as R
from .db import STATUS_NOT_STARTED, Database
from .excel_io import ImportFailed, export_workbook, import_workbook, record_key
from .notifications import matter_key
from .reimport import NEW, NOT_IN_FILE, UPDATED, apply_import, plan_import
from .services import TrackerService

log = logging.getLogger("immigration_tracker.shared")
SYNC_BY = "Shared tracker"
_BIG_REMOVAL = 5  # a sync removing at least this many records, and more than half of them, is held for confirmation


def _key(name: str, cid: int) -> str:
    return f"shared_{name}:{cid}"


# --- link -----------------------------------------------------------------------------------------

def shared_path(db: Database, cid: int | None) -> Path | None:
    if cid is None:
        return None
    value = db.get_setting(_key("file", cid))
    return Path(value) if value else None


def shared_clients(db: Database) -> dict[int, Path]:
    """Active clients linked to a shared workbook."""
    return {c.id: p for c in db.clients() if (p := shared_path(db, c.id)) is not None}


def is_shared(db: Database, cid: int | None) -> bool:
    return shared_path(db, cid) is not None


def link(db: Database, cid: int, path: str | Path) -> None:
    for name in ("stamp", "error", "warnings", "held", "synced"):
        db.set_setting(_key(name, cid), "")
    db.set_shared_actions(cid, {})
    db.set_setting(_key("file", cid), str(Path(path).resolve()))
    db.log_activity("Shared tracker linked", detail=f"{db.get_client(cid).name}: {path}", client_id=cid)


def unlink(db: Database, cid: int) -> None:
    path = shared_path(db, cid)
    for name in ("file", "stamp", "error", "warnings", "held", "synced"):
        db.set_setting(_key(name, cid), "")
    db.set_shared_actions(cid, {})
    db.log_activity("Shared tracker unlinked", detail=f"{db.get_client(cid).name}: {path}", client_id=cid)


@dataclass
class Status:
    path: Path | None
    synced: str = ""      # ISO time of the last successful read
    error: str = ""
    warnings: list[str] = field(default_factory=list)
    held: str = ""        # a sync waiting for confirmation
    sender: str = ""      # computer that sends this client's reminders ("" = none)


def status(db: Database, cid: int) -> Status:
    path = shared_path(db, cid)
    return Status(path, db.get_setting(_key("synced", cid)), db.get_setting(_key("error", cid)),
                  [w for w in db.get_setting(_key("warnings", cid)).split("\n") if w],
                  db.get_setting(_key("held", cid)), sender_of(path) if path else "")


# --- reminder sender --------------------------------------------------------------------------------

def computer_name() -> str:
    return os.environ.get("COMPUTERNAME") or platform.node() or "this computer"


def sender_file(path: Path) -> Path:
    return path.with_name(f"{path.stem} - reminder sender.txt")


def sender_of(path: Path) -> str:
    try:
        return sender_file(path).read_text(encoding="utf-8").splitlines()[0].strip()
    except (OSError, IndexError, UnicodeDecodeError):
        return ""


def claim_sender(path: Path) -> None:
    """Make this computer the one that sends the reminder emails for the workbook's client."""
    sender_file(path).write_text(
        f"{computer_name()}\n{os.environ.get('USERNAME', '')}\n{datetime.now():%Y-%m-%d %H:%M}\n\n"
        "This computer sends the Immigration Tracker reminder emails for this tracker. Don't edit this file: use "
        "Data & Settings > Import & backups > Shared tracker > Send reminders from this laptop.\n", encoding="utf-8")


def is_sender(db: Database, cid: int | None) -> bool:
    path = shared_path(db, cid)
    return path is not None and sender_of(path).upper() == computer_name().upper()


def may_send(db: Database, cid: int | None) -> bool:
    """A client's reminders are sent here unless it is shared and another computer is its sender."""
    return not is_shared(db, cid) or is_sender(db, cid)


# --- create ---------------------------------------------------------------------------------------

def _record_keys(db: Database, cid: int) -> dict[tuple[str, int], str]:
    keys = {(R.SRC_EQ, p.id): record_key(R.SRC_EQ, p) for p in db.eq_positions(cid)}
    keys.update({(R.SRC_CERPAC, c.id): record_key(R.SRC_CERPAC, c) for c in db.cerpacs(cid)})
    for source in R.PERMITS:
        keys.update({(source, p.id): record_key(source, p) for p in db.permits(source, cid)})
    return keys


def current_actions(db: Database, cid: int, today: date | None = None) -> dict[str, str]:
    """Each record's Action status in the app (the status of its latest expiry), by record_key."""
    statuses = db.matter_statuses()
    latest: dict[tuple[str, int], tuple[date, str]] = {}
    for e in TrackerService(db, today, cid).events:
        k, item = (e.source, e.record_id), (e.anchor or e.when, statuses.get(matter_key(e), STATUS_NOT_STARTED))
        if k not in latest or item[0] >= latest[k][0]:
            latest[k] = item
    keys = _record_keys(db, cid)
    return {keys[k]: s for k, (_, s) in latest.items() if s != STATUS_NOT_STARTED and k in keys}


def create(db: Database, cid: int, path: str | Path, today: date | None = None, lifespan_years: int | None = None) -> Path:
    """Write the client's records to a new shared workbook, link the client to it and make this laptop the sender."""
    path = Path(path)
    svc = TrackerService(db, today, cid)
    export_workbook(str(path), db.eq_positions(cid), db.cerpacs(cid), lifespan_years or svc.lifespan_years,
                    {s: db.permits(s, cid) for s in R.PERMITS}, shared=True, actions=current_actions(db, cid, today))
    link(db, cid, path)
    claim_sender(path)
    return path


# --- sync -----------------------------------------------------------------------------------------

@dataclass
class SyncResult:
    changed: bool = False   # records or statuses changed in the app
    error: str = ""
    held: str = ""
    summary: str = ""


def _stamp(path: Path) -> str:
    st = path.stat()
    return f"{st.st_mtime_ns}:{st.st_size}"


def read(path: Path):
    """Read a copy of the workbook, so Excel or OneDrive can keep writing the real file meanwhile."""
    fd, tmp = tempfile.mkstemp(suffix=".xlsx", prefix="shared-tracker-")
    os.close(fd)
    try:
        try:
            shutil.copyfile(path, tmp)
        except PermissionError as exc:
            raise ImportFailed("The shared tracker is being saved or synced right now; it will be read again "
                               "shortly.") from exc
        return import_workbook(tmp, allow_empty=True)
    finally:
        try:
            os.remove(tmp)
        except OSError:
            pass


def _fail(db: Database, cid: int, message: str) -> SyncResult:
    db.set_setting(_key("error", cid), message)
    return SyncResult(error=message)


def sync_client(db: Database, cid: int, force: bool = False, confirm_removal: bool = False,
                today: date | None = None) -> SyncResult:
    """Mirror the client's shared workbook into the app when it has changed since the last read."""
    path = shared_path(db, cid)
    if path is None:
        return SyncResult()
    try:
        stamp = _stamp(path)
    except OSError:
        return _fail(db, cid, f"The shared tracker can't be found at {path}. Check that OneDrive is running and "
                              "the shared folder is synced to this laptop (Add shortcut to My files).")
    if not force and not confirm_removal and stamp == db.get_setting(_key("stamp", cid)):
        return SyncResult()
    try:
        rep = read(path)
    except ImportFailed as exc:
        return _fail(db, cid, str(exc))
    except Exception as exc:  # a damaged or half-synced file: keep the last good data and try again later
        log.exception("Reading the shared tracker failed")
        return _fail(db, cid, f"The shared tracker could not be read ({exc}). The last synced data is shown.")

    plan = plan_import(db.eq_positions(cid), rep.positions, db.cerpacs(cid), rep.cerpacs,
                       {s: db.permits(s, cid) for s in rep.permits}, rep.permits, mirror=True,
                       cerpac_notes_in_file=rep.cerpac_notes)
    existing = len(db.eq_positions(cid)) + len(db.cerpacs(cid)) + sum(len(db.permits(s, cid)) for s in R.PERMITS)
    removing = plan.not_in_file
    if removing >= _BIG_REMOVAL and removing * 2 > existing and not confirm_removal:
        held = (f"The shared tracker no longer has {removing} of the {existing} records in the app. If rows were "
                "deleted by mistake, restore an earlier version of the workbook in OneDrive (Version history). "
                "If the removal is intended, click Apply removal.")
        db.set_setting(_key("held", cid), held)
        db.set_setting(_key("error", cid), "")
        return SyncResult(held=held)

    res = SyncResult()
    if plan.has_changes:
        if removing:
            try:
                db.backup("before-shared-sync")
            except Exception:  # the sync still goes ahead; Activity History records what was removed
                log.exception("Backup before shared sync failed")
        apply_import(db, plan, remove_missing=True, source=f"shared tracker ({path.name})", client_id=cid)
        res.changed = True
        n = {a: sum(1 for c in plan.all() if c.action == a) for a in (NEW, UPDATED, NOT_IN_FILE)}
        res.summary = f"{n[NEW]} added, {n[UPDATED]} updated, {n[NOT_IN_FILE]} removed"
    warnings = list(rep.warnings)
    warnings += [f"The workbook has no {R.PERMITS[s].plural} sheet, so the app's {R.PERMITS[s].plural} were left as "
                 "they are" for s in R.PERMITS if s not in rep.permits]
    status_warnings, statuses_changed = apply_actions(db, cid, rep.actions, today)
    warnings += status_warnings
    res.changed = res.changed or statuses_changed
    db.set_setting(_key("stamp", cid), stamp)
    db.set_setting(_key("synced", cid), datetime.now().isoformat(timespec="seconds"))
    db.set_setting(_key("error", cid), "")
    db.set_setting(_key("held", cid), "")
    db.set_setting(_key("warnings", cid), "\n".join(warnings[:200]))
    return res


def apply_actions(db: Database, cid: int, actions: dict[str, str],
                  today: date | None = None) -> tuple[list[str], bool]:
    """Set each item's Action status from the workbook. Returns (warnings about statuses not carried over to a new
    expiry, whether any status changed)."""
    changed = False
    keys = _record_keys(db, cid)
    matters: dict[str, set[str]] = {}
    events: dict[str, R.Event] = {}
    for e in TrackerService(db, today, cid).events:
        rk = keys.get((e.source, e.record_id))
        if rk:
            m = matter_key(e)
            matters.setdefault(rk, set()).add(m)
            events.setdefault(m, e)
    previous = db.shared_actions(cid)
    stored: dict[str, tuple[str, set[str]]] = {}
    wanted: dict[str, str] = {}
    warnings = []
    for rk, current in matters.items():
        action = actions.get(rk, STATUS_NOT_STARTED)
        prev = previous.get(rk)
        if prev is None or prev[0] != action:  # a status typed (or changed) for the current expiry
            applied = set(current)
        else:  # unchanged since the last read: it only covers the items it was set for
            applied = prev[1] & current
            if action != STATUS_NOT_STARTED and current - applied:
                e = events[next(iter(current - applied))]
                warnings.append(f"{e.source} {e.person or e.position}: the dates changed, so its Action status "
                                f"'{action}' applies to the old expiry only. Set it back to Not started, then update "
                                "it when the new expiry is handled.")
        stored[rk] = (action, applied if prev is None or prev[0] != action else prev[1])
        for m in applied:
            wanted[m] = action
    db.set_shared_actions(cid, stored)
    statuses = db.matter_statuses()
    for m, e in events.items():
        want = wanted.get(m, STATUS_NOT_STARTED)
        if statuses.get(m, STATUS_NOT_STARTED) != want:
            expiry = (e.anchor or e.when).strftime("%d-%b-%Y")
            db.set_matter_status(m, want, f"{e.source} {e.position} / {e.person} (expires {expiry})", by=SYNC_BY)
            changed = True
    return warnings, changed


def sync_all(db: Database, force: bool = False, today: date | None = None) -> list[tuple[int, SyncResult]]:
    """Sync every linked client; never raises (a failed read keeps the last synced data)."""
    out = []
    for cid in shared_clients(db):
        try:
            out.append((cid, sync_client(db, cid, force=force, today=today)))
        except Exception as exc:
            log.exception("Shared tracker sync failed")
            out.append((cid, _fail(db, cid, f"Sync failed: {exc}")))
    return out
