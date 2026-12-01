"""Add/Edit dialogs with validation and a live preview of the computed Excel fields."""
from __future__ import annotations

import re
from datetime import date, timedelta

from PySide6.QtCore import QDate, Qt
from PySide6.QtWidgets import (QApplication, QCheckBox, QComboBox, QDateEdit, QDialog, QFormLayout,
                               QHBoxLayout, QLabel, QLineEdit, QMessageBox, QPushButton, QScrollArea,
                               QSpinBox, QVBoxLayout, QWidget)

from .. import rules as R
from ..db import Cerpac, Client, ClientUser, EQPosition, Permit
from .widgets import fmt_date, make_searchable, role_combo


class OptionalDate(QWidget):
    """A date input that can be blank (an empty Excel cell).

    Optional dates always show a "Set" tick box. Required dates hide it once a date is present; a required
    date that is still missing (e.g. a row imported without it) shows the tick box unticked, so the dialog
    never quietly fills in today's date — the form asks for the real date instead."""

    def __init__(self, value: date | None, optional: bool = True, name: str = ""):
        super().__init__()
        self.optional = optional
        lay = QHBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(8)
        self.edit = QDateEdit()
        self.edit.setCalendarPopup(True)
        self.edit.setDisplayFormat("dd-MMM-yyyy")
        self.edit.setMinimumWidth(150)
        self.edit.setAccessibleName(name)
        # A blank date shows "Not set" (Qt shows the special text when the date equals the minimum date).
        self.edit.setMinimumDate(self.BLANK)
        self.edit.setSpecialValueText("Not set")
        self.enabled = QCheckBox("Set")
        self.enabled.setToolTip("Tick to enter this date; untick to leave it blank")
        self.enabled.setAccessibleName(f"{name}: set" if name else "Set date")
        self.enabled.toggled.connect(self._toggled)
        lay.addWidget(self.edit, 1)
        lay.addWidget(self.enabled)
        self.set_value(value)

    BLANK = QDate(1900, 1, 1)

    def _toggled(self, on: bool) -> None:
        self.edit.setEnabled(on)
        if on and self.edit.date() == self.BLANK:
            self.edit.setDate(QDate.currentDate())
        elif not on:
            self.edit.setDate(self.BLANK)

    def set_value(self, value: date | None) -> None:
        self.edit.setDate(QDate(value.year, value.month, value.day) if value else self.BLANK)
        self.enabled.setChecked(value is not None)
        self.edit.setEnabled(value is not None)
        self.enabled.setVisible(self.optional or value is None)

    def value(self) -> date | None:
        if not self.enabled.isChecked() or self.edit.date() == self.BLANK:
            return None
        return self.edit.date().toPython()

    def setFocus(self) -> None:  # noqa: N802 (Qt naming)
        (self.edit if self.enabled.isChecked() else self.enabled).setFocus()


def _label(text: str) -> QLabel:
    lbl = QLabel(text)
    lbl.setObjectName("FormLabel")
    return lbl


class _BaseDialog(QDialog):
    def __init__(self, title: str, parent=None):
        super().__init__(parent)
        self.setWindowTitle(title)
        self.setModal(True)
        self.setMinimumWidth(520)
        self.setMinimumHeight(360)

        screen = (parent.screen() if parent is not None else None) or QApplication.primaryScreen()
        avail = screen.availableGeometry()
        self.resize(600, min(720, int(avail.height() * 0.85)))

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setStyleSheet("QScrollArea { border: none; }")
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        scroll.setVerticalScrollBarPolicy(Qt.ScrollBarAsNeeded)

        inner = QWidget()
        inner.setMinimumWidth(480)
        self.root = QVBoxLayout(inner)
        self.root.setContentsMargins(24, 24, 24, 20)
        self.root.setSpacing(16)
        heading = QLabel(title)
        heading.setObjectName("SectionTitle")
        self.root.addWidget(heading)
        self.form = QFormLayout()
        self.form.setLabelAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        self.form.setFieldGrowthPolicy(QFormLayout.ExpandingFieldsGrow)
        self.form.setHorizontalSpacing(16)
        self.form.setVerticalSpacing(12)
        self.root.addLayout(self.form)

        scroll.setWidget(inner)
        outer.addWidget(scroll, 1)
        # Validation messages sit just above the buttons so they are always visible.
        self.error = QLabel()
        self.error.setObjectName("FormError")
        self.error.setWordWrap(True)
        self.error.setVisible(False)
        self.error.setAccessibleName("Form error")
        err_row = QHBoxLayout()
        err_row.setContentsMargins(24, 12, 24, 0)
        err_row.addWidget(self.error)
        outer.addLayout(err_row)
        self._button_layout = QHBoxLayout()
        self._button_layout.setContentsMargins(0, 0, 0, 0)
        outer.addLayout(self._button_layout)
        self._focus_on_error: QWidget | None = None

    def add_buttons(self, save_text: str = "Save") -> None:
        row = QHBoxLayout()
        row.addStretch()
        cancel = QPushButton("Cancel")
        save = QPushButton(save_text)
        save.setObjectName("Primary")
        save.setDefault(True)
        cancel.clicked.connect(self.reject)
        save.clicked.connect(self._on_save)
        row.addWidget(cancel)
        row.addWidget(save)
        row.setContentsMargins(24, 16, 24, 24)
        row.setSpacing(8)
        self._button_layout.addLayout(row)

    def fail(self, message: str, widget: QWidget | None = None) -> str:
        """Used by validate(): remember which field to focus, and return the message."""
        self._focus_on_error = widget
        return message

    def _on_save(self) -> None:
        self._focus_on_error = None
        error = self.validate()
        self.error.setText(error or "")
        self.error.setVisible(bool(error))
        if error:
            if self._focus_on_error is not None:
                self._focus_on_error.setFocus()
            return
        question = self.confirmation()
        if question and QMessageBox.question(self, "Please confirm", question,
                                             QMessageBox.Yes | QMessageBox.No, QMessageBox.No) != QMessageBox.Yes:
            return
        self.accept()

    def validate(self) -> str | None:
        """Blocking problems; the message is shown in the form."""
        return None

    def confirmation(self) -> str | None:
        """Unusual but allowed input; the user is asked to confirm before saving."""
        return None


def _preview_html(items: list[tuple[str, str]], per_row: int = 4) -> str:
    cells = "".join(
        f"<td style='padding:4px 18px 6px 0'><span style='color:#667085;font-size:11px'>{k}</span><br><b>{v}</b></td>"
        + ("</tr><tr>" if i % per_row == per_row - 1 else "")
        for i, (k, v) in enumerate(items))
    return f"<table><tr>{cells}</tr></table>"


def _hint(text: str) -> QLabel:
    lbl = QLabel(text)
    lbl.setObjectName("Muted")
    lbl.setWordWrap(True)
    return lbl


def _sn_question(sn_owner: str | None, sn: int) -> str | None:
    if sn_owner:
        return (f"S/N {sn} is already used by '{sn_owner}' for this client. Duplicate S/Ns make re-imports harder "
                "to match.\n\nSave anyway?")
    return None


class EQDialog(_BaseDialog):
    def __init__(self, rec: EQPosition, today: date, lifespan_years: int = R.DEFAULT_LIFESPAN_YEARS, parent=None,
                 sn_owner=lambda sn: None, holder: str = ""):
        super().__init__("Edit EQ position" if rec.id else "New EQ position", parent)
        self.rec, self.today, self.lifespan, self._sn_owner = rec, today, lifespan_years, sn_owner
        self.holder = holder
        self.sn = QSpinBox()
        self.sn.setRange(1, 99999)
        self.sn.setValue(rec.sn or 1)
        self.sn.setAccessibleName("S/N")
        self.title = QLineEdit(rec.title)
        self.title.setPlaceholderText("e.g. ENGINEERING ADVISOR")
        self.title.setAccessibleName("EQ position title")
        self.first_grant = OptionalDate(rec.first_grant, optional=False, name="First grant")
        self.fmi = OptionalDate(rec.fmi_approval, optional=False, name="Most recent FMI approval")
        self.day_before = QCheckBox("Expires the day before the 2-year anniversary")
        self.day_before.setChecked(bool(rec.day_before))
        self.day_before.setToolTip("e.g. FMI approval 10-Jul-2024: expires 09-Jul-2026 instead of 10-Jul-2026")
        self.notes = QLineEdit(rec.notes)
        self.notes.setAccessibleName("Notes")

        self.form.addRow(_label("S/N"), self.sn)
        self.form.addRow(_label("EQ position title"), self.title)
        self.form.addRow(_label("First grant"), self.first_grant)
        self.form.addRow(_label("Most recent FMI approval"), self.fmi)
        self.form.addRow(_label("EQ expiry"), self.day_before)
        self.form.addRow(_label("Notes"), self.notes)
        self.root.addWidget(_hint(
            "EQ expiry = most recent FMI approval + 2 years. Update the FMI approval date whenever a renewal is "
            "approved; every EQ date and notice below recalculates.\n"
            + (f"Held by: {holder}. " if holder else "No expat holds this position (vacant). ")
            + "The expat on a position and their CERPAC are recorded on the CERPAC page."))

        self.preview = QLabel()
        self.preview.setObjectName("Computed")
        self.preview.setTextFormat(Qt.RichText)
        self.root.addWidget(self.preview)
        for d in (self.first_grant, self.fmi):
            d.edit.dateChanged.connect(self._refresh)
            d.enabled.toggled.connect(self._refresh)
        self.day_before.toggled.connect(self._refresh)
        self._refresh()
        self.add_buttons()
        self.title.setFocus()

    def _refresh(self) -> None:
        c = R.compute_eq(self.first_grant.value(), self.fmi.value(), self.today, self.lifespan, self.holder,
                         self.day_before.isChecked())
        shelf = "Expired" if c.shelf_life_months is None and c.expiry else c.shelf_life_months
        items = [
            ("EQ expiry", fmt_date(c.expiry)), ("EQ notification (12 mo)", fmt_date(c.eq_notification)),
            ("Blackout (6 mo)", fmt_date(c.blackout_date)), ("EQ status", c.status),
            ("Lifespan end", fmt_date(c.validity)), ("Renewal", c.lifecycle or "—"),
            ("Shelf life", (f"{shelf} month{'s' if shelf != 1 else ''}" if isinstance(shelf, int)
                            else (shelf or "—"))),
            ("Heads-up (8 mo)", fmt_date(c.lead_to_blackout)),
        ]
        self.preview.setText(_preview_html(items))

    def validate(self) -> str | None:
        if not self.title.text().strip():
            return self.fail("Enter the EQ position title.", self.title)
        if self.first_grant.value() is None:
            return self.fail("Enter the first grant date (tick “Set”, then pick the date).", self.first_grant)
        if self.fmi.value() is None:
            return self.fail("Enter the most recent FMI approval date (tick “Set”, then pick the date).", self.fmi)
        if self.fmi.value() < self.first_grant.value():
            return self.fail("The most recent FMI approval can't be earlier than the first grant.", self.fmi)
        return None

    def confirmation(self) -> str | None:
        if self.fmi.value() > self.today:
            return (f"The FMI approval date ({fmt_date(self.fmi.value())}) is in the future. Is that correct?")
        return _sn_question(self._sn_owner(self.sn.value()), self.sn.value())

    def result_record(self) -> EQPosition:
        return EQPosition(
            id=self.rec.id, sn=self.sn.value(), title=self.title.text().strip().upper(),
            first_grant=self.first_grant.value(), fmi_approval=self.fmi.value(),
            notes=self.notes.text().strip(), client_id=self.rec.client_id, day_before=self.day_before.isChecked(),
        )


class PermitDialog(_BaseDialog):
    """Add/edit one Temporary Work Permit or business visa."""

    def __init__(self, ptype: R.PermitType, rec: Permit, today: date, parent=None, sn_owner=lambda sn: None):
        super().__init__(f"{'Edit' if rec.id else 'New'} {ptype.name}", parent)
        self.ptype, self.rec, self.today, self._sn_owner = ptype, rec, today, sn_owner
        self.sn = QSpinBox()
        self.sn.setRange(1, 99999)
        self.sn.setValue(rec.sn or 1)
        self.sn.setAccessibleName("S/N")
        self.expat = QLineEdit(rec.expat)
        self.expat.setPlaceholderText("Full name of the expat")
        self.expat.setAccessibleName("Name of expat")
        self.approval = OptionalDate(rec.approval_date, name=ptype.approval_label)
        self.expiry = OptionalDate(rec.expiry, name="Expiry date")
        self.arrival = OptionalDate(rec.arrival, name="Arrival date")
        self.departed = OptionalDate(rec.departed, name="Actual departure")
        self.notes = QLineEdit(rec.notes)
        self.notes.setAccessibleName("Notes")
        for label, w in (("S/N", self.sn), ("Name of expat", self.expat), (ptype.approval_label, self.approval),
                         ("Expiry date", self.expiry), ("Arrival date", self.arrival),
                         ("Actual departure", self.departed), ("Notes", self.notes)):
            self.form.addRow(_label(label), w)
        self.root.addWidget(_hint(
            f"Expected departure = arrival date + {ptype.stay_days} days. The notice goes out {ptype.notice_days} days "
            "before it (or before the expiry date while no arrival is recorded). Record the actual departure when the "
            "expat has left: that stops the reminders."))
        self.preview = QLabel()
        self.preview.setObjectName("Computed")
        self.preview.setTextFormat(Qt.RichText)
        self.root.addWidget(self.preview)
        for d in (self.expiry, self.arrival, self.departed):
            d.edit.dateChanged.connect(self._refresh)
            d.enabled.toggled.connect(self._refresh)
        self._refresh()
        self.add_buttons()
        self.expat.setFocus()

    def _refresh(self) -> None:
        c = R.compute_permit(self.ptype, self.expiry.value(), self.arrival.value(), self.departed.value(), self.today)
        self.preview.setText(_preview_html([
            ("Expected departure", fmt_date(c.departure)), ("Notice date", fmt_date(c.notice)), ("Status", c.status),
            ("Date check", R.PT_CONFLICT if c.conflict else "OK" if c.due else "—"),
        ], per_row=2))

    def validate(self) -> str | None:
        approval, expiry, arrival, departed = (w.value() for w in (self.approval, self.expiry, self.arrival,
                                                                   self.departed))
        if not self.expat.text().strip():
            return self.fail("Enter the expat's name.", self.expat)
        if approval and expiry and expiry < approval:
            return self.fail(f"The expiry date can't be earlier than the {self.ptype.approval_label.lower()}.", self.expiry)
        if departed and not arrival:
            return self.fail("Enter the arrival date before the actual departure.", self.arrival)
        if departed and departed < arrival:
            return self.fail("The actual departure can't be earlier than the arrival.", self.departed)
        if departed and departed > self.today:
            return self.fail("The actual departure can't be in the future; leave it blank until the expat has left.",
                             self.departed)
        return None

    def confirmation(self) -> str | None:
        approval, expiry, arrival = self.approval.value(), self.expiry.value(), self.arrival.value()
        problems = []
        if arrival and approval and arrival < approval:
            problems.append(f"The arrival is earlier than the {self.ptype.approval_label.lower()}.")
        if arrival and expiry:
            departure = arrival + timedelta(days=self.ptype.stay_days)
            if arrival > expiry:
                problems.append("The arrival is later than the expiry date.")
            elif departure > expiry and not self.departed.value():
                problems.append(f"The expected departure ({fmt_date(departure)}) is after the expiry date "
                                f"({fmt_date(expiry)}).")
        sn = _sn_question(self._sn_owner(self.sn.value()), self.sn.value())
        if problems:
            return "\n".join(problems) + "\n\n" + (sn or "Save anyway?")
        return sn

    def result_record(self) -> Permit:
        return Permit(id=self.rec.id, sn=self.sn.value(), expat=" ".join(self.expat.text().split()),
                      approval_date=self.approval.value(), expiry=self.expiry.value(), arrival=self.arrival.value(),
                      departed=self.departed.value(), notes=self.notes.text().strip(), client_id=self.rec.client_id)


class DepartureDialog(_BaseDialog):
    """Record the actual departure date on one or more TWP / business visa records."""

    def __init__(self, recs: list[Permit], today: date, parent=None):
        n = len(recs)
        super().__init__(f"Record departure · {n} expat{'s' if n != 1 else ''}", parent)
        self.recs, self.today = recs, today
        self.root.insertWidget(1, _hint(", ".join(r.expat for r in recs[:4]) + (f" and {n - 4} more" if n > 4 else "")))
        self.when = OptionalDate(today, optional=False, name="Actual departure")
        self.form.addRow(_label("Actual departure"), self.when)
        self.root.addWidget(_hint("The date the expat left the country. Their reminders stop and they show as Departed."))
        self.root.addStretch()
        self.add_buttons("Apply")

    def validate(self) -> str | None:
        when = self.when.value()
        if when is None:
            return self.fail("Enter the departure date.", self.when)
        if when > self.today:
            return self.fail("The departure can't be in the future.", self.when)
        bad = [r.expat for r in self.recs if r.arrival is None or when < r.arrival]
        if bad:
            return self.fail("No arrival is recorded on or before this date for: " + ", ".join(bad[:5])
                             + (f" and {len(bad) - 5} more." if len(bad) > 5 else "."), self.when)
        return None

    def value(self) -> date:
        return self.when.value()


class CerpacDialog(_BaseDialog):
    """Add/edit one expat's CERPAC and choose the EQ position the expat holds.

    positions: [(id, label, eq_computed, holder)] for this client's EQ positions; holder is who else holds it."""

    def __init__(self, rec: Cerpac, today: date, positions: list[tuple[int, str, R.EQComputed, str]], parent=None,
                 sn_owner=lambda sn: None):
        super().__init__("Edit CERPAC" if rec.id else "New CERPAC", parent)
        self.rec, self.today, self._sn_owner = rec, today, sn_owner
        self._positions = {pid: (label, calc, holder) for pid, label, calc, holder in positions}
        self.sn = QSpinBox()
        self.sn.setRange(1, 99999)
        self.sn.setValue(rec.sn or 1)
        self.sn.setAccessibleName("S/N")
        self.expat = QLineEdit(rec.expat)
        self.expat.setPlaceholderText("Full name of the expat")
        self.expat.setAccessibleName("Expat")
        self.position = QComboBox()
        self.position.setAccessibleName("EQ position")
        self.position.addItem(f"— {R.NO_EQ_POSITION} —", None)
        for pid, label, _calc, holder in positions:
            self.position.addItem(label + (f"   (held by {holder})" if holder else "   (vacant)"), pid)
        make_searchable(self.position, "Type to search EQ positions")
        idx = self.position.findData(rec.eq_id)
        self.position.setCurrentIndex(idx if idx >= 0 else 0)
        self.cerpac = OptionalDate(rec.cerpac_expiry, name="CERPAC expiry")
        self.notes = QLineEdit(rec.notes)
        self.notes.setAccessibleName("Notes")

        self.form.addRow(_label("S/N"), self.sn)
        self.form.addRow(_label("Expat"), self.expat)
        self.form.addRow(_label("EQ position held"), self.position)
        self.form.addRow(_label("CERPAC expiry"), self.cerpac)
        self.form.addRow(_label("Notes"), self.notes)
        self.root.addWidget(_hint(
            "CERPAC notices go out 4 months and 1 month before the CERPAC expiry. A CERPAC can't be renewed on an "
            "EQ position that is in blackout (6 months to EQ expiry) or expired."))
        self.preview = QLabel()
        self.preview.setObjectName("Computed")
        self.preview.setTextFormat(Qt.RichText)
        self.root.addWidget(self.preview)
        self.cerpac.edit.dateChanged.connect(self._refresh)
        self.cerpac.enabled.toggled.connect(self._refresh)
        self.position.currentIndexChanged.connect(self._refresh)
        self.position.currentTextChanged.connect(self._refresh)
        self._refresh()
        self.add_buttons()
        self.expat.setFocus()

    def _picked(self) -> int:
        """Index of the list item matching the text shown (the box is editable for searching); -1 if none."""
        return self.position.findText(self.position.currentText())

    def _eq_id(self) -> int | None:
        i = self._picked()
        data = self.position.itemData(i) if i >= 0 else None
        return data if data in self._positions else None

    def _refresh(self) -> None:
        c = R.compute_cerpac(self.cerpac.value(), self.today)
        pos = self._positions.get(self._eq_id())
        eq = pos[1] if pos else None
        self.preview.setText(_preview_html([
            ("CERPAC notice 1 (4 mo)", fmt_date(c.notification)),
            ("CERPAC notice 2 (1 mo)", fmt_date(c.final_notification)),
            ("CERPAC status", c.status),
            ("EQ status", eq.status if eq else R.NO_EQ_POSITION),
            ("EQ expiry", fmt_date(eq.expiry) if eq else "—"),
            ("EQ blackout", fmt_date(eq.blackout_date) if eq else "—"),
        ], per_row=3))

    def validate(self) -> str | None:
        if not self.expat.text().strip():
            return self.fail("Enter the expat's name.", self.expat)
        if self._picked() < 0:
            return self.fail("Choose an EQ position from the list (or “No EQ position”).", self.position)
        return None

    def confirmation(self) -> str | None:
        pos = self._positions.get(self._eq_id())
        if pos and pos[2]:
            return (f"{pos[0]} is already held by {pos[2]}. An EQ position normally has one expat.\n\n"
                    "Link this CERPAC to it anyway?")
        return _sn_question(self._sn_owner(self.sn.value()), self.sn.value())

    def result_record(self) -> Cerpac:
        return Cerpac(id=self.rec.id, sn=self.sn.value(), expat=" ".join(self.expat.text().split()),
                      eq_id=self._eq_id(), cerpac_expiry=self.cerpac.value(), notes=self.notes.text().strip(),
                      client_id=self.rec.client_id)


class FmiUpdateDialog(_BaseDialog):
    """Set the most recent FMI approval date on one or more EQ positions at once."""

    def __init__(self, recs: list[EQPosition], today: date, lifespan_years: int = R.DEFAULT_LIFESPAN_YEARS,
                 parent=None):
        n = len(recs)
        super().__init__(f"Update FMI approval · {n} position{'s' if n != 1 else ''}", parent)
        self.recs, self.today, self.lifespan = recs, today, lifespan_years
        names = ", ".join(r.title for r in recs[:4]) + (f" and {n - 4} more" if n > 4 else "")
        self.root.insertWidget(1, _hint(names))
        current = {r.fmi_approval for r in recs}
        start = current.pop() if len(current) == 1 else None
        self.fmi = OptionalDate(start or today, optional=False, name="Most recent FMI approval")
        self.form.addRow(_label("Most recent FMI approval"), self.fmi)
        self.root.addWidget(_hint("EQ expiry = FMI approval + 2 years. The EQ notification (12 months), blackout "
                                  "(6 months) and renewal state recalculate for every selected position."))
        self.preview = QLabel()
        self.preview.setObjectName("Computed")
        self.preview.setTextFormat(Qt.RichText)
        self.root.addWidget(self.preview)
        self.fmi.edit.dateChanged.connect(self._refresh)
        self._refresh()
        self.add_buttons("Apply")

    def _refresh(self) -> None:
        fmi = self.fmi.value()
        calcs = [R.compute_eq(r.first_grant, fmi, self.today, self.lifespan, day_before=r.day_before) for r in self.recs]
        c = calcs[0]

        def summary(values):
            counts: dict[str, int] = {}
            for v in values:
                counts[v or "—"] = counts.get(v or "—", 0) + 1
            return " · ".join(f"{v} {k}" if len(values) > 1 else k for k, v in counts.items())

        self.preview.setText(_preview_html([
            ("New EQ expiry", fmt_date(c.expiry)), ("EQ notification (12 mo)", fmt_date(c.eq_notification)),
            ("Blackout (6 mo)", fmt_date(c.blackout_date)), ("EQ status", summary([x.status for x in calcs])),
            ("Renewal", summary([x.lifecycle for x in calcs])),
        ], per_row=3))

    def validate(self) -> str | None:
        fmi = self.fmi.value()
        bad = [r.title for r in self.recs if r.first_grant and fmi < r.first_grant]
        if bad:
            return self.fail("The FMI approval can't be earlier than the first grant of: " + ", ".join(bad[:5])
                             + (f" and {len(bad) - 5} more." if len(bad) > 5 else "."), self.fmi)
        return None

    def confirmation(self) -> str | None:
        if self.fmi.value() > self.today:
            return f"The FMI approval date ({fmt_date(self.fmi.value())}) is in the future. Is that correct?"
        return None

    def value(self) -> date:
        return self.fmi.value()


INDUSTRIES = [
    "Banking & financial services", "Construction & engineering", "Consumer goods & retail",
    "Energy — oil & gas", "Energy — power & renewables", "Healthcare & life sciences", "Manufacturing",
    "Mining & metals", "Professional services", "Public sector", "Technology & telecoms",
    "Transport & logistics",
]

_EMAIL = re.compile(r"^[^@\s<>,;\"']+@[^@\s<>,;\"']+\.[A-Za-z]{2,}$")  # same rule the email sender uses


def _compact(dialog: QDialog, height: int) -> None:
    dialog.setMinimumHeight(0)
    dialog.resize(560, height)


class ClientDialog(_BaseDialog):
    """Add or edit a client: name (unique) and an optional industry picked from a list or typed."""

    def __init__(self, client: Client | None = None, taken_names: list[str] = (), industries: list[str] = (),
                 parent=None, archived_names: list[str] = ()):
        super().__init__("Edit client" if client else "New client", parent)
        self.client = client
        own = {client.name.strip().lower() if client else ""}
        self._taken = {n.strip().lower() for n in taken_names} - own
        self._archived = {n.strip().lower() for n in archived_names} - own
        self.name = QLineEdit(client.name if client else "")
        self.name.setPlaceholderText("e.g. Acme Nigeria Ltd")
        self.name.setMaxLength(120)
        self.name.setAccessibleName("Client name")
        self.industry = QComboBox()
        self.industry.addItems(sorted(set(INDUSTRIES) | {i for i in industries if i}))
        make_searchable(self.industry, "Choose from the list or type your own (optional)")
        self.industry.setCurrentIndex(-1)
        self.industry.setEditText(client.industry if client else "")
        self.form.addRow(_label("Client name"), self.name)
        self.form.addRow(_label("Industry"), self.industry)
        self.root.addWidget(_hint("After adding the client, add its team members: an Owner (receives every "
                                  "reminder), then any Managers and Partners for escalations."))
        self.root.addStretch()
        self.add_buttons("Save changes" if client else "Add client")
        _compact(self, 340)
        self.name.setFocus()

    def validate(self) -> str | None:
        name = " ".join(self.name.text().split())
        if not name:
            return self.fail("Enter the client name.", self.name)
        if name.lower() in self._archived:
            return self.fail(f"A client called '{name}' was archived. Restore it with “Archived clients…” "
                             "instead of creating it again.", self.name)
        if name.lower() in self._taken:
            return self.fail(f"A client called '{name}' already exists. Choose it from the client list instead.",
                             self.name)
        return None

    def values(self) -> tuple[str, str]:
        return " ".join(self.name.text().split()), self.industry.currentText().strip()


class TeamMemberDialog(_BaseDialog):
    """Add or edit a client team member. The client is a dropdown only when there is more than one client."""

    def __init__(self, clients: list[Client], client_id: int | None, member: ClientUser | None = None,
                 emails_for=lambda client_id: set(), default_role: str = "Owner", parent=None):
        super().__init__("Edit team member" if member else "Add team member", parent)
        self.member, self._emails_for = member, emails_for
        self._fixed_client = member.client_id if member else (clients[0].id if len(clients) == 1 else None)
        self.client = QComboBox()
        for c in clients:
            self.client.addItem(c.name + (f"  ·  {c.industry}" if c.industry else ""), c.id)
        self.client.setCurrentIndex(max(self.client.findData(client_id), 0))
        self.client.setToolTip("The client this person works on")
        if self._fixed_client is None:
            self.form.addRow(_label("Client"), self.client)
        else:
            fixed = next((c for c in clients if c.id == self._fixed_client), None)
            name = QLabel(fixed.name if fixed else "")
            name.setObjectName("ClientName")
            self.form.addRow(_label("Client"), name)

        self.name = QLineEdit(member.name if member else "")
        self.name.setPlaceholderText("Full name")
        self.email = QLineEdit(member.email if member else "")
        self.email.setPlaceholderText("name@company.com")
        if member:
            self.email.setReadOnly(True)
            self.email.setToolTip("To change the email, remove this member and add them again.")
        self.role = role_combo(member.role if member else default_role)
        self.active = QCheckBox("Active — receives reminders for this client")
        self.active.setChecked(member.active if member else True)
        self.form.addRow(_label("Name"), self.name)
        self.form.addRow(_label("Email"), self.email)
        self.form.addRow(_label("Role"), self.role)
        if member:
            self.form.addRow(QLabel(), self.active)
        self.root.addWidget(_hint("The same reminder rules apply to every client: the Owner gets each notice "
                                  "first; if it is still not started, Managers and then Partners are escalated to."))
        self.root.addStretch()
        self.add_buttons("Save changes" if member else "Add team member")
        _compact(self, 420 if member else 400)
        (self.name if member else self.email).setFocus()

    @property
    def client_id(self) -> int:
        return self._fixed_client if self._fixed_client is not None else self.client.currentData()

    def validate(self) -> str | None:
        email = self.email.text().strip()
        if not _EMAIL.match(email):
            return self.fail("Enter a valid email address, e.g. name@company.com.", self.email)
        if not self.member and email.lower() in {e.lower() for e in self._emails_for(self.client_id)}:
            return self.fail(f"{email} is already a team member on this client.", self.email)
        return None

    def values(self) -> tuple[str, str, str, bool]:
        """(email, name, role, active)"""
        return self.email.text().strip(), self.name.text().strip(), self.role.currentData(), self.active.isChecked()
