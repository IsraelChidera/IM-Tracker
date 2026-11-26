"""Compare an Excel import with the records already in the app, so a second import updates
instead of wiping.

EQ positions are matched by S/N + title, then by title alone when that title is unique on both sides.
CERPACs are matched by expat name (a row without a name matches the CERPAC already on that position).
Merge rules (file wins, except where a blank cell would erase app data):
- dates: a blank/unreadable date in the file keeps the date already in the app
- notes: a blank in the file keeps the app's notes
- TWPs and business visas are matched by expat name and approval / issue date, then by name alone when it is unique
  on both sides. A new approval / issue date is a new document, so blank cells then clear the old dates.
  A register whose sheet is not in the file is left untouched.
- mirror=True (shared tracker): the file is the single source of truth, so a blank cell clears the app's value too
  (except CERPAC notes when the file has no CERPAC NOTES column), and a CERPAC on the 'Other CERPACs' sheet without an
  EQ position is unlinked from its position.
- who holds a position: the file wins. A CERPAC whose position the file shows as vacant (or held by someone
  else) is unlinked from it; the CERPAC itself is kept unless "Replace" is chosen.
"""
from __future__ import annotations

from dataclasses import dataclass, field, fields, replace

from . import rules as R
from .db import FIELD_LABELS, ITEM_CERPAC, ITEM_EQ, ITEM_PERMIT, Cerpac, EQPosition, Permit, show_value

NEW, UPDATED, UNCHANGED, NOT_IN_FILE = "New", "Updated", "Unchanged", "Not in file"
EQ, CERPAC = "EQ", "CERPAC"

_EQ_FIELDS = ("sn", "title", "first_grant", "fmi_approval", "day_before", "notes")
_CERPAC_FIELDS = ("expat", "cerpac_expiry", "notes")  # a CERPAC keeps its own S/N
_PERMIT_DATES = ("approval_date", "expiry", "arrival", "departed")
_PERMIT_FIELDS = ("sn", "expat", *_PERMIT_DATES, "notes")
_KEEP_IF_BLANK = {"first_grant", "fmi_approval", "cerpac_expiry", "notes", "day_before", *_PERMIT_DATES}
_NONE = "(none)"


@dataclass
class Change:
    action: str                     # NEW / UPDATED / UNCHANGED / NOT_IN_FILE
    record: EQPosition | Cerpac | Permit  # the record to save (merged), or the existing one for NOT_IN_FILE
    changed: list[tuple[str, object, object]] = field(default_factory=list)  # (field, old, new)
    kind: str = EQ                  # EQ, CERPAC or a rules.PERMITS source
    # EQ: index of the row in the file. CERPAC: index (in the file) of the position it sits on; None keeps the
    # record's current link, except NOT_IN_FILE CERPACs with an eq_id change, which are unlinked.
    index: int | None = None

    def describe(self) -> str:
        r = self.record
        head = f"EQ #{r.sn or '-'} {r.title}" if self.kind == EQ else f"{self.kind} {r.expat or '(name not set)'}"
        if self.changed and self.action in (UPDATED, NOT_IN_FILE):
            text = f"{head}: " + ", ".join(f"{FIELD_LABELS[f]} {_show(o)} -> {_show(n)}" for f, o, n in self.changed)
            return text + (" (not in file)" if self.action == NOT_IN_FILE else "")
        return f"{head}: {self.action.lower()}"


@dataclass
class ImportPlan:
    positions: list[Change] = field(default_factory=list)
    cerpacs: list[Change] = field(default_factory=list)
    permits: dict[str, list[Change]] = field(default_factory=dict)  # source -> changes; only registers in the file

    def all(self) -> list[Change]:
        return self.positions + self.cerpacs + [c for changes in self.permits.values() for c in changes]

    def count(self, action: str, kind: str = EQ) -> int:
        return sum(1 for c in self.all() if c.kind == kind and c.action == action)

    @property
    def has_changes(self) -> bool:
        return any(c.action != UNCHANGED for c in self.all())

    @property
    def not_in_file(self) -> int:
        return sum(1 for c in self.all() if c.action == NOT_IN_FILE)

    def changes(self) -> list[Change]:
        return [c for c in self.all() if c.action != UNCHANGED]


_show = show_value


def _norm(title: str) -> str:
    return " ".join((title or "").split()).upper()


def _match(existing: list, incoming: list) -> tuple[list[tuple[object, object]], list, list]:
    """Returns (pairs of (existing, incoming), unmatched incoming, unmatched existing)."""
    left = list(existing)
    pairs, rest = [], []
    for rec in incoming:
        hit = next((e for e in left if e.sn == rec.sn and _norm(e.title) == _norm(rec.title)), None)
        if hit is None:
            rest.append(rec)
        else:
            left.remove(hit)
            pairs.append((hit, rec))
    unmatched = []
    for rec in rest:
        t = _norm(rec.title)
        same_left = [e for e in left if _norm(e.title) == t]
        same_rest = [r for r in rest if _norm(r.title) == t]
        if len(same_left) == 1 and len(same_rest) == 1:  # unique title on both sides: S/N was renumbered
            left.remove(same_left[0])
            pairs.append((same_left[0], rec))
        else:
            unmatched.append(rec)
    return pairs, unmatched, left


def _merge(old, new, names, keep=_KEEP_IF_BLANK) -> tuple[object, list]:
    merged = replace(old)
    changed = []
    for name in names:
        value = getattr(new, name)
        if name in keep and value in (None, ""):
            continue
        if (getattr(old, name) or None) != (value or None):
            changed.append((name, getattr(old, name), value))
            setattr(merged, name, value)
    return merged, changed


def plan_import(existing: list[EQPosition], incoming: list[EQPosition],
                existing_cerpacs: list[Cerpac] = (), incoming_cerpacs: list[tuple[int | None, Cerpac]] = (),
                existing_permits: dict[str, list[Permit]] | None = None,
                incoming_permits: dict[str, list[Permit]] | None = None, mirror: bool = False,
                cerpac_notes_in_file: bool = True) -> ImportPlan:
    keep = {"day_before"} if mirror else _KEEP_IF_BLANK  # day_before None: the file doesn't say
    cp_keep = keep if cerpac_notes_in_file or not mirror else keep | {"notes"}
    index_of = {id(rec): i for i, rec in enumerate(incoming)}
    pairs, new, gone = _match(existing, incoming)
    plan = ImportPlan()
    target: dict[int, int | None] = {}  # file row -> id of the existing position it updates (None = new)
    for old, rec in pairs:
        merged, changed = _merge(old, rec, _EQ_FIELDS, keep)
        i = index_of[id(rec)]
        target[i] = old.id
        plan.positions.append(Change(UPDATED if changed else UNCHANGED, merged, changed, EQ, i))
    for rec in new:
        i = index_of[id(rec)]
        target[i] = None
        plan.positions.append(Change(NEW, replace(rec, id=None), kind=EQ, index=i))
    plan.positions.extend(Change(NOT_IN_FILE, old, kind=EQ) for old in gone)

    titles = {p.id: p.title for p in existing}
    left = list(existing_cerpacs)
    for i, rec in incoming_cerpacs:
        want = target.get(i) if i is not None else None  # existing position id the CERPAC should sit on
        if rec.expat:
            same = [c for c in left if _norm(c.expat) == _norm(rec.expat)]
            hit = next((c for c in same if want is not None and c.eq_id == want), same[0] if same else None)
        else:
            hit = next((c for c in left if want is not None and c.eq_id == want), None)
        new_title = incoming[i].title if i is not None else _NONE
        if hit is None:
            plan.cerpacs.append(Change(NEW, replace(rec, id=None), [("eq_id", _NONE, new_title)], CERPAC, i))
            continue
        left.remove(hit)
        merged, changed = _merge(hit, rec, _CERPAC_FIELDS, cp_keep)
        if i is not None and (want is None or hit.eq_id != want):
            changed.append(("eq_id", titles.get(hit.eq_id, _NONE), new_title))
        elif i is None and mirror and hit.eq_id is not None:  # listed without an EQ position
            changed.append(("eq_id", titles.get(hit.eq_id, _NONE), _NONE))
            merged.eq_id = None
        plan.cerpacs.append(Change(UPDATED if changed else UNCHANGED, merged, changed, CERPAC, i))
    # CERPACs only in the app. If the file shows their position (vacant or held by someone else), the file wins:
    # they are unlinked from it.
    in_file = {pid for pid in target.values() if pid is not None}
    for old in left:
        changed = [("eq_id", titles.get(old.eq_id, _NONE), _NONE)] if old.eq_id in in_file else []
        plan.cerpacs.append(Change(NOT_IN_FILE, old, changed, CERPAC))
    for source, recs in (incoming_permits or {}).items():
        plan.permits[source] = _plan_permits(source, (existing_permits or {}).get(source, []), recs, keep)
    return plan


def _plan_permits(source: str, existing: list[Permit], incoming: list[Permit], keep=_KEEP_IF_BLANK) -> list[Change]:
    left, rest, pairs = list(existing), [], {}
    for rec in incoming:  # same expat and same document
        hit = next((e for e in left if _norm(e.expat) == _norm(rec.expat) and e.approval_date == rec.approval_date), None)
        if hit is None:
            rest.append(rec)
        else:
            left.remove(hit)
            pairs[id(rec)] = hit
    for rec in rest:  # same expat, unique on both sides: dates filled in, corrected or renewed
        same_left = [e for e in left if _norm(e.expat) == _norm(rec.expat)]
        if len(same_left) == 1 and sum(_norm(r.expat) == _norm(rec.expat) for r in rest) == 1:
            left.remove(same_left[0])
            pairs[id(rec)] = same_left[0]
    out = []
    for rec in incoming:
        old = pairs.get(id(rec))
        if old is None:
            out.append(Change(NEW, replace(rec, id=None), kind=source))
            continue
        renewed = bool(old.approval_date and rec.approval_date and old.approval_date != rec.approval_date)
        merged, changed = _merge(old, rec, _PERMIT_FIELDS, keep)
        if renewed:  # a new document: the old one's dates must not be carried over into blank cells
            for name in ("expiry", "arrival", "departed"):
                if getattr(rec, name) is None and getattr(old, name) is not None:
                    changed.append((name, getattr(old, name), None))
                    setattr(merged, name, None)
        out.append(Change(UPDATED if changed else UNCHANGED, merged, changed, source))
    return out + [Change(NOT_IN_FILE, old, kind=source) for old in left]


def _update(db, table: str, rec) -> None:
    cols = [f.name for f in fields(rec) if f.name != "id"]
    db.conn.execute(f"UPDATE {table} SET {', '.join(c + ' = ?' for c in cols)} WHERE id = ?",
                    [_db_value(getattr(rec, c)) for c in cols] + [rec.id])


def apply_import(db, plan: ImportPlan, remove_missing: bool, source: str = "",
                 client_id: int | None = None) -> dict:
    """Writes the plan into one client in one transaction (all-or-nothing) and records it in Activity History.
    Returns EQ position counts, with the CERPAC counts under "CERPACs" and each permit register's under its source."""
    cid = client_id if client_id is not None else db.default_client_id()
    counts = {NEW: 0, UPDATED: 0, UNCHANGED: 0, "Removed": 0, "Kept": 0}
    cp_counts = dict(counts)
    permit_counts = {source: dict(counts) for source in plan.permits}
    source_label = source or "the file"
    ids: dict[int, int] = {}  # file row -> saved position id
    with db.conn:
        for change in plan.positions:
            rec = change.record
            if change.action == NEW:
                rec.client_id = cid
                db._insert("eq_positions", rec)
                db._log("Imported", ITEM_EQ, rec.title, detail=f"Added from {source}" if source else "Added",
                        client_id=cid)
            elif change.action == UPDATED:
                _update(db, "eq_positions", rec)
                for name, old, new in change.changed:
                    db._log("Updated by import", ITEM_EQ, rec.title, FIELD_LABELS[name], _show(old), _show(new),
                            source or None, client_id=cid)
            elif change.action == NOT_IN_FILE:
                if remove_missing:
                    db.conn.execute("DELETE FROM eq_positions WHERE id = ?", (rec.id,))
                    db._log("Removed by import", ITEM_EQ, rec.title, detail=f"Not in {source or 'the file'}",
                            client_id=cid)
                    counts["Removed"] += 1
                else:
                    counts["Kept"] += 1
                continue
            ids[change.index] = rec.id
            counts[change.action] += 1

        for change in plan.cerpacs:
            rec, label = change.record, change.record.expat or "(name not set)"
            if change.action == NOT_IN_FILE:
                if remove_missing:
                    db.conn.execute("DELETE FROM cerpacs WHERE id = ?", (rec.id,))
                    db._log("Removed by import", ITEM_CERPAC, label, detail=f"Not in {source or 'the file'}",
                            client_id=cid)
                    cp_counts["Removed"] += 1
                else:
                    if change.changed:  # the file shows its position as vacant or held by someone else
                        db.conn.execute("UPDATE cerpacs SET eq_id = NULL WHERE id = ?", (rec.id,))
                        _, old, new = change.changed[0]
                        db._log("Updated by import", ITEM_CERPAC, label, FIELD_LABELS["eq_id"], _show(old),
                                _show(new), source or None, client_id=cid)
                    cp_counts["Kept"] += 1
                continue
            if change.index is not None:
                rec.eq_id = ids.get(change.index)
            if change.action == NEW:
                rec.client_id = cid
                db._insert("cerpacs", rec)
                db._log("Imported", ITEM_CERPAC, label, detail=f"Added from {source}" if source else "Added",
                        client_id=cid)
            elif change.action == UPDATED:
                _update(db, "cerpacs", rec)
                for name, old, new in change.changed:
                    db._log("Updated by import", ITEM_CERPAC, label, FIELD_LABELS[name], _show(old), _show(new),
                            source or None, client_id=cid)
            cp_counts[change.action] += 1

        for source, changes in plan.permits.items():
            table, item, n = R.PERMITS[source].table, ITEM_PERMIT[source], permit_counts[source]
            for change in changes:
                rec = change.record
                if change.action == NOT_IN_FILE:
                    if remove_missing:
                        db.conn.execute(f"DELETE FROM {table} WHERE id = ?", (rec.id,))
                        db._log("Removed by import", item, rec.expat, detail=f"Not in {source_label}", client_id=cid)
                    n["Removed" if remove_missing else "Kept"] += 1
                    continue
                if change.action == NEW:
                    rec.client_id = cid
                    db._insert(table, rec)
                    db._log("Imported", item, rec.expat, detail=f"Added from {source_label}", client_id=cid)
                elif change.action == UPDATED:
                    _update(db, table, rec)
                    for name, old, new in change.changed:
                        db._log("Updated by import", item, rec.expat, FIELD_LABELS[name], _show(old), _show(new),
                                source_label, client_id=cid)
                n[change.action] += 1

        removed_or_kept = (f"{counts['Removed']} removed" if remove_missing
                           else f"{counts['Kept']} not in file kept")
        cp_removed_or_kept = (f"{cp_counts['Removed']} removed" if remove_missing
                              else f"{cp_counts['Kept']} not in file kept")
        db._log("Workbook imported", detail=(
            f"{source + ': ' if source else ''}EQ positions: {counts[NEW]} added, {counts[UPDATED]} updated, "
            f"{counts[UNCHANGED]} unchanged, {removed_or_kept}. CERPACs: {cp_counts[NEW]} added, "
            f"{cp_counts[UPDATED]} updated, {cp_counts[UNCHANGED]} unchanged, {cp_removed_or_kept}."
            + "".join(f" {R.PERMITS[s].plural}: {n[NEW]} added, {n[UPDATED]} updated, {n[UNCHANGED]} unchanged, "
                      + (f"{n['Removed']} removed." if remove_missing else f"{n['Kept']} not in file kept.")
                      for s, n in permit_counts.items())), client_id=cid)
    counts["CERPACs"] = cp_counts
    counts.update(permit_counts)
    return counts


def _db_value(v):
    if isinstance(v, bool):
        return int(v)
    return v.isoformat() if hasattr(v, "isoformat") else v
