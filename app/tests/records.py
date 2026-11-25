"""Test helper: an EQ position and (unless vacant) the CERPAC of the expat holding it."""
from __future__ import annotations

import os
from datetime import date
from pathlib import Path

from immigration_tracker.db import Cerpac, Database, EQPosition

WORKBOOK = Path(os.environ.get("IT_WORKBOOK") or Path(__file__).resolve().parents[2] /
                "Updated (TWP) - Expatriate Quota  CERPAC Tracker.xlsx")


def add_eq(db: Database, sn: int | None, title: str, first_grant: date | None, fmi: date | None, expat: str = "",
           cerpac_expiry: date | None = None, client_id: int | None = None) -> int:
    """Saves the EQ position (and a linked CERPAC when there is an expat or CERPAC date); returns the position id."""
    p = EQPosition(None, sn, title, first_grant, fmi, client_id=client_id)
    pid = db.save_eq(p)
    if expat or cerpac_expiry:
        db.save_cerpac(Cerpac(None, sn, expat, pid, cerpac_expiry, client_id=p.client_id))
    return pid
