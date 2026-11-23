"""Compare an Excel import with the EQ positions already in the app, so a second import updates instead of wiping.

Records are matched by S/N + title, then by title alone when that title is unique on both sides.
Merge rules (file wins, except where a blank cell would erase app data):
- dates: a blank/unreadable date in the file keeps the date already in the app
- expat names: the file wins, including blank (= the position is now vacant)
- notes: a blank in the file keeps the app's notes
"""
from __future__ import annotations

from dataclasses import dataclass, field, fields, replace

from .db import FIELD_LABELS, ITEM_EQ, EQPosition, show_value

NEW, UPDATED, UNCHANGED, NOT_IN_FILE = "New", "Updated", "Unchanged", "Not in file"

_EQ_FIELDS = ("sn", "title", "first_grant", "fmi_approval", "expat", "cerpac_expiry", "notes")
_KEEP_IF_BLANK = {"first_grant", "fmi_approval", "cerpac_expiry", "notes"}


@dataclass
class Change:
    action: str                     # NEW / UPDATED / UNCHANGED / NOT_IN_FILE
    record: EQPosition              # the record to save (merged), or the existing one for NOT_IN_FILE
    changed: list[tuple[str, object, object]] = field(default_factory=list)  # (field, old, new)

    def describe(self) -> str:
        r = self.record
        head = f"EQ #{r.sn or '-'} {r.title}"
        if self.action == UPDATED:
            return f"{head}: " + ", ".join(f"{FIELD_LABELS[f]} {_show(o)} -> {_show(n)}" for f, o, n in self.changed)
        return f"{head}: {self.action.lower()}"


@dataclass
class ImportPlan:
    positions: list[Change] = field(default_factory=list)

    def count(self, action: str) -> int:
        return sum(1 for c in self.positions if c.action == action)

    @property
    def has_changes(self) -> bool:
        return any(c.action != UNCHANGED for c in self.positions)

    @property
    def not_in_file(self) -> int:
        return self.count(NOT_IN_FILE)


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


def _merge(old: EQPosition, new: EQPosition) -> Change:
    merged = replace(old)
    changed = []
    for name in _EQ_FIELDS:
        value = getattr(new, name)
        if name in _KEEP_IF_BLANK and value in (None, ""):
            continue
        if (getattr(old, name) or None) != (value or None):
            changed.append((name, getattr(old, name), value))
            setattr(merged, name, value)
    return Change(UPDATED if changed else UNCHANGED, merged, changed)


def plan_import(existing: list[EQPosition], incoming: list[EQPosition]) -> ImportPlan:
    pairs, new, gone = _match(existing, incoming)
    plan = ImportPlan()
    plan.positions.extend(_merge(old, rec) for old, rec in pairs)
    plan.positions.extend(Change(NEW, replace(rec, id=None)) for rec in new)
    plan.positions.extend(Change(NOT_IN_FILE, old) for old in gone)
    return plan


def apply_import(db, plan: ImportPlan, remove_missing: bool, source: str = "",
                 client_id: int | None = None) -> dict[str, int]:
    """Writes the plan into one client in one transaction (all-or-nothing) and records it in Activity History."""
    cid = client_id if client_id is not None else db.default_client_id()
    counts = {NEW: 0, UPDATED: 0, UNCHANGED: 0, "Removed": 0, "Kept": 0}
    with db.conn:
        for change in plan.positions:
            rec = change.record
            if change.action == NEW:
                rec.client_id = cid
                db._insert("eq_positions", rec)
                db._log("Imported", ITEM_EQ, rec.title, detail=f"Added from {source}" if source else "Added",
                        client_id=cid)
            elif change.action == UPDATED:
                cols = [f.name for f in fields(rec) if f.name != "id"]
                db.conn.execute(f"UPDATE eq_positions SET {', '.join(c + ' = ?' for c in cols)} WHERE id = ?",
                                [_db_value(getattr(rec, c)) for c in cols] + [rec.id])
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
            counts[change.action] += 1
        db._log("Workbook imported", detail=(
            f"{source + ': ' if source else ''}{counts[NEW]} added, {counts[UPDATED]} updated, "
            f"{counts[UNCHANGED]} unchanged, " + (f"{counts['Removed']} removed" if remove_missing
                                                   else f"{counts['Kept']} not in file kept")), client_id=cid)
    return counts


def _db_value(v):
    return v.isoformat() if hasattr(v, "isoformat") else v
