"""Expiry email alerts: due-date logic, digest email, Outlook/SMTP delivery and Windows scheduling."""
from __future__ import annotations

import base64
import html
import logging
import os
import re
import smtplib
import ssl
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from email.message import EmailMessage
from pathlib import Path
from xml.sax.saxutils import escape as xml_escape

from . import rules as R
from .db import ROLES, STATUS_DONE, STATUS_NOT_STARTED, Database
from .services import TrackerService

log = logging.getLogger("immigration_tracker.alerts")

ALERT_KINDS = list(R.ALL_KINDS)
NOTICE_THRESHOLD = 0  # sent_alerts.threshold value for one-off notices
TASK_NAME = "ImmigrationTracker Expiry Alerts"
_EMAIL_RE = re.compile(r"^[^@\s<>,;\"']+@[^@\s<>,;\"']+\.[A-Za-z]{2,}$")


def valid_email(email: str) -> bool:
    return bool(_EMAIL_RE.match(email.strip()))


def parse_thresholds(text: str) -> list[int]:
    values = sorted({int(p) for p in re.split(r"[,\s]+", text.strip()) if p.isdigit() and 0 < int(p) <= 365})
    return values or [7, 3, 1]


# --- Which alerts are due ---------------------------------------------------

@dataclass
class DueAlert:
    event: R.Event
    threshold: int
    days_left: int  # days until the expiry (notices) or until the milestone (countdown reminders)

    @property
    def key(self) -> str:
        return event_key(self.event)

    @property
    def is_notice(self) -> bool:
        return self.threshold == NOTICE_THRESHOLD

    @property
    def expiry(self) -> date:
        return self.event.anchor or self.event.when

    @property
    def label(self) -> str:
        return "Notice" if self.is_notice else f"{self.threshold}-day reminder"


def client_prefix(e: R.Event) -> str:
    """Keys are per client, so the same position title at two clients never shares reminders or status."""
    return f"C{e.client_id}|" if e.client_id else ""


def event_key(e: R.Event) -> str:
    # Content-based (not row id) so re-importing the workbook doesn't resend reminders;
    # the due date is included so a renewed/edited date starts a fresh reminder cycle.
    return f"{client_prefix(e)}{e.source}|{e.position.upper()}|{e.person.upper()}|{e.kind}|{e.when.isoformat()}"


def matter_key(e: R.Event) -> str:
    """One item to act on: all milestones leading to the same expiry of the same position/expat.
    A renewed expiry date gives a new key, so its status and escalation start afresh."""
    return f"{client_prefix(e)}{e.source}|{e.position.upper()}|{e.person.upper()}|{(e.anchor or e.when).isoformat()}"


def due_alerts(events: list[R.Event], today: date, thresholds: list[int], kinds: set[str],
               already_sent: set[tuple[str, int]], done: set[str] = frozenset()) -> list[DueAlert]:
    """Notices (EQ 12 months, CERPAC 4 and 1 month) go out once from their date until the expiry; the latest
    notice for an expiry supersedes earlier ones. Other milestones get countdown reminders at the tightest
    threshold reached (catches up if a run was missed). Items marked Done get nothing more."""
    ths = sorted(thresholds)
    out: list[DueAlert] = []
    notices: dict[tuple, R.Event] = {}
    for e in events:
        if e.kind not in kinds or matter_key(e) in done:
            continue
        if e.kind in R.NOTICE_KINDS:
            if e.when <= today and e.anchor and e.anchor >= today:
                group = (e.client_id, e.source, e.position.upper(), e.person.upper(), e.anchor)
                if group not in notices or e.when > notices[group].when:
                    notices[group] = e
            continue
        days = (e.when - today).days
        if days < 0 or days > ths[-1]:
            continue
        t = next(t for t in ths if days <= t)
        if (event_key(e), t) not in already_sent:
            out.append(DueAlert(e, t, days))
    for e in notices.values():
        if (event_key(e), NOTICE_THRESHOLD) not in already_sent:
            out.append(DueAlert(e, NOTICE_THRESHOLD, (e.anchor - today).days))
    return sorted(out, key=lambda a: (a.days_left, a.expiry, a.event.position))


# --- Escalation -------------------------------------------------------------------
# Stage n is stored in sent_alerts as threshold -n under the key "ESC|<matter>", so each stage goes out once.
STAGE_ROLE = {1: "Owner", 2: "Manager", 3: "Partner"}
STAGE_SETTING = {1: "escalate_owner_days", 2: "escalate_manager_days", 3: "escalate_partner_days"}
ESC_PREFIX = "ESC|"


@dataclass
class Escalation:
    event: R.Event        # the first milestone emailed for this item
    stage: int
    first_sent: date
    days_waiting: int
    today: date

    @property
    def matter(self) -> str:
        return matter_key(self.event)

    @property
    def key(self) -> str:
        return ESC_PREFIX + self.matter

    @property
    def threshold(self) -> int:
        return -self.stage

    @property
    def role(self) -> str:
        return STAGE_ROLE[self.stage]

    @property
    def expiry(self) -> date:
        return self.event.anchor or self.event.when

    @property
    def days_left(self) -> int:
        return (self.expiry - self.today).days

    @property
    def label(self) -> str:
        return "Second reminder (Owner)" if self.stage == 1 else f"Escalation to {self.role}"


def stage_label(threshold: int) -> str:
    if threshold == NOTICE_THRESHOLD:
        return "Notice"
    if threshold > 0:
        return f"{threshold}-day"
    return "Second reminder (Owner)" if threshold == -1 else f"Escalation to {STAGE_ROLE.get(-threshold, '?')}"


def escalation_days(db: Database) -> dict[int, int]:
    """Days after the first email for each stage; 0 switches a stage off."""
    out = {}
    for stage, key in STAGE_SETTING.items():
        try:
            out[stage] = max(0, int(db.get_setting(key) or 0))
        except ValueError:
            out[stage] = 0
    return out


def due_escalations(events: list[R.Event], sent: list[tuple[str, int, str]], statuses: dict[str, str],
                    today: date, days: dict[int, int], since: date | None = None) -> list[Escalation]:
    """Items still 'Not started' some days after their first notice/reminder (counted from `since` at the
    earliest). Only the highest stage reached is sent (catch-up after the PC was off), and a stage is never
    sent twice."""
    by_key = {event_key(e): e for e in events}
    first: dict[str, tuple[date, R.Event]] = {}
    done_stage: dict[str, int] = {}
    for key, threshold, sent_at in sent:
        if key.startswith(ESC_PREFIX):
            m = key[len(ESC_PREFIX):]
            done_stage[m] = max(done_stage.get(m, 0), -threshold)
            continue
        e = by_key.get(key)
        if e is None or threshold < 0:  # milestone no longer exists (e.g. date renewed)
            continue
        when = date.fromisoformat(sent_at[:10])
        if since and when < since:
            when = since
        m = matter_key(e)
        if m not in first or when < first[m][0]:
            first[m] = (when, e)
    out = []
    for m, (when, e) in first.items():
        if statuses.get(m, STATUS_NOT_STARTED) != STATUS_NOT_STARTED:
            continue
        waited = (today - when).days
        reached = [s for s, d in days.items() if d > 0 and waited >= d]
        if reached and max(reached) > done_stage.get(m, 0):
            out.append(Escalation(e, max(reached), when, waited, today))
    return sorted(out, key=lambda x: (-x.stage, x.days_left, x.event.position))


# --- Email content ------------------------------------------------------------
# Layout: a header band with the client, a one-line summary, then one compact table per register (EQ positions,
# CERPACs, TWPs, business visas) sorted by the soonest expiry. Each item is one row (who / what / when / time left) with its next step
# on a short line underneath. Only tables and inline styles are used, so Outlook (Word engine), Gmail and phones
# all render it the same; the content is at most 680px wide.

_FONT = "Segoe UI,Helvetica,Arial,sans-serif"
_INK, _MUTED, _LINE, _HEAD_BG = "#101828", "#667085", "#EAECF0", "#F9FAFB"
_BRAND = "#1F3A5F"

# Short notice names: the section already says EQ or CERPAC.
_KIND_SHORT = {
    R.EV_EQ_NOTIFY: "12-month notice", R.EV_HEADS_UP: "Blackout in 2 months", R.EV_BLACKOUT: "Blackout starts",
    R.EV_EXPIRY: "Expiry", R.EV_CERPAC_NOTIFY: "4-month notice", R.EV_CERPAC_FINAL_NOTIFY: "1-month notice",
    R.EV_CERPAC_EXPIRY: "Expiry",
}
for _p in R.PERMIT_TYPES:
    _KIND_SHORT.update({_p.ev_departure_notify: f"{_p.notice_days}-day departure notice",
                        _p.ev_departure: "Expected departure",
                        _p.ev_expiry_notify: f"{_p.notice_days}-day expiry notice", _p.ev_expiry: "Expiry"})
# (source, section title, singular noun, plural noun) in the order the registers appear in emails.
_REGISTERS = [(R.SRC_EQ, "EQ positions", "EQ position", "EQ positions"), (R.SRC_CERPAC, "CERPACs", "CERPAC", "CERPACs"),
              *((p.source, p.plural, p.short, p.plural if p is R.BUSINESS_VISA else f"{p.short}s")
                for p in R.PERMIT_TYPES)]
_DEFAULT_ACTION = {
    R.EV_EXPIRY: "Renew the EQ, or update the FMI approval date if already renewed.",
    R.EV_CERPAC_EXPIRY: "Renew the CERPAC, or record the new expiry date if already renewed.",
}


def _days_text(d: int) -> str:
    if d < 0:
        return f"{-d} day{'s' if d != -1 else ''} ago"
    if d == 0:
        return "today"
    if d == 1:
        return "tomorrow"
    if d >= 60:
        return f"in {d} days (~{round(d / 30.4)} months)"
    return f"in {d} days"


def _time_left(d: int, overdue: str = "Expired") -> tuple[str, str, str]:
    """(label, text colour, background) for the time-left marker: red ≤ 1 month, orange ≤ 4 months."""
    if d < 0:
        label = overdue
    elif d == 0:
        label = "Today"
    elif d == 1:
        label = "Tomorrow"
    elif d < 60:
        label = f"{d} days"
    else:
        label = f"{round(d / 30.4)} months"
    if d <= 31:
        return label, "#B42318", "#FEF3F2"
    if d <= 124:
        return label, "#B93815", "#FEF6EE"
    return label, "#344054", "#F2F4F7"


def _action(e: R.Event) -> str:
    """The 'what to do' part of a milestone's description, without the repeated expiry date."""
    text = e.detail.strip()
    first = text.split(". ")[0]
    if ": " in first:
        text = text.split(": ", 1)[1]
    elif first.startswith(("EQ expires", "CERPAC expires")):
        text = text.split(". ", 1)[1] if ". " in text else ""
    text = text.strip() or _DEFAULT_ACTION.get(e.kind, "")
    return text[:1].upper() + text[1:]


def _esc(v) -> str:
    return html.escape(str(v))


def _pill(days: int, overdue: str = "Expired") -> str:
    label, fg, bg = _time_left(days, overdue)
    return (f"<span style='display:inline-block;padding:2px 8px;border-radius:10px;background:{bg};color:{fg};"
            f"font-weight:600;font-size:12px;white-space:nowrap'>{_esc(label)}</span>")


@dataclass
class _Item:
    """One row of an email table."""
    source: str
    position: str
    person: str
    notice: str
    expiry: date
    days: int            # days until the expiry
    action: str
    extra: str = ""      # escalations: how long it has waited
    departure: bool = False  # `expiry` is an expected departure, not a document expiry

    @property
    def who(self) -> str:
        return self.position if self.source == R.SRC_EQ else self.person


def _section(title: str, items: list[_Item], extra_header: str = "") -> str:
    source = items[0].source
    person_first = source != R.SRC_EQ
    permit = source in R.PERMITS
    heads = ["EQ position", "Expat"] if not person_first else ["Expat", "Document" if permit else "EQ position"]
    heads += ["Notice"]
    heads += [extra_header] if extra_header else []
    heads += ["Due date" if permit else "Expires"]
    widths = ["28%", "28%"] + [""] * (len(heads) - 2)  # who / where get the room; dates and markers stay narrow
    th = "".join(
        f"<th class='c' align='left'{f' width={w!r}' if w else ''} style='padding:8px 8px;font-size:11px;font-weight:600;color:{_MUTED};"
        f"text-transform:uppercase;letter-spacing:.4px;border-bottom:1px solid {_LINE}'>{h}</th>"
        for h, w in zip(heads, widths))
    rows = []
    cell = f"padding:10px 8px 2px;font-size:13px;color:{_INK};vertical-align:top"
    for it in items:
        first, second = (it.person, it.position) if person_first else (it.position, it.person)
        cells = [f"<td class='c' style='{cell};font-weight:600'>{_esc(first)}</td>",
                 f"<td class='c' style='{cell}'>{_esc(second)}</td>",
                 f"<td class='c' style='{cell}'>{_esc(it.notice)}</td>"]
        if extra_header:
            cells.append(f"<td class='c' style='{cell};color:#B42318;font-weight:600'>{_esc(it.extra)}</td>")
        # Expiry date with the time-left marker under it: one column, so it also fits a phone screen.
        cells.append(f"<td class='c' style='{cell};white-space:nowrap'>{it.expiry:%d %b %Y}<br>"
                     f"<span style='display:inline-block;margin-top:4px'>{_pill(it.days, 'Overdue' if it.departure else 'Expired')}</span></td>")
        rows.append("<tr>" + "".join(cells) + "</tr>")
        rows.append(f"<tr><td class='c' colspan='{len(heads)}' style='padding:0 8px 10px;font-size:12px;color:{_MUTED};"
                    f"border-bottom:1px solid {_LINE}'>&#8594; {_esc(it.action)}</td></tr>")
    return (f"<tr><td class='px' style='padding:20px 24px 0'>"
            f"<div style='font-size:14px;font-weight:700;color:{_INK};margin:0 0 6px'>{_esc(title)} "
            f"<span style='font-weight:400;color:{_MUTED}'>({len(items)})</span></div>"
            f"<table role='presentation' width='100%' cellspacing='0' cellpadding='0' "
            f"style='border-collapse:collapse;font-family:{_FONT}'><tr>{th}</tr>{''.join(rows)}</table>"
            f"</td></tr>")


def _sections(items: list[_Item], extra_header: str = "") -> str:
    out = []
    for source, title, *_ in _REGISTERS:
        part = sorted((i for i in items if i.source == source), key=lambda i: (i.days, i.position, i.person))
        if part:
            out.append(_section(title, part, extra_header))
    return "".join(out)


def _frame(client: str, heading: str, summary: str, body: str, footer: list[str], today: date,
           accent: str = _BRAND, test: bool = False) -> str:
    banner = (f"<tr><td class='px' style='padding:10px 24px;background:#FFFAEB;color:#93370D;font-size:12px;"
              f"border-bottom:1px solid #FEDF89'><b>TEST EMAIL</b> &middot; a sample of what your team receives, "
              f"using current records. No reminders were marked as sent.</td></tr>") if test else ""
    foot = "".join(f"<p style='margin:0 0 6px'>{_esc(line)}</p>" for line in footer if line)
    return f"""<!DOCTYPE html><html><head><meta name="viewport" content="width=device-width,initial-scale=1">
<style>@media (max-width:480px){{.o{{padding:8px 0!important}} .px{{padding-left:12px!important;padding-right:12px!important}}
.c{{padding-left:4px!important;padding-right:4px!important}}}}</style></head>
<body style="margin:0;padding:0;background:#F2F4F7">
<table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="background:#F2F4F7;font-family:{_FONT}">
<tr><td class="o" align="center" style="padding:24px 12px">
<!--[if mso]><table role="presentation" width="680" align="center" cellspacing="0" cellpadding="0"><tr><td><![endif]-->
<table role="presentation" width="100%" cellspacing="0" cellpadding="0" bgcolor="#FFFFFF"
       style="width:100%;max-width:680px;background:#FFFFFF;border:1px solid {_LINE};border-collapse:collapse">
  <tr><td class="px" bgcolor="{_BRAND}" style="padding:14px 24px;background:{_BRAND}">
    <table role="presentation" width="100%" cellspacing="0" cellpadding="0"><tr>
      <td style="color:#FFFFFF;font-size:12px;letter-spacing:.6px;font-family:{_FONT}">IMMIGRATION TRACKER{(' &middot; ' + _esc(client.upper())) if client else ''}</td>
      <td align="right" style="color:#C7D2E3;font-size:12px;white-space:nowrap;font-family:{_FONT}">{today:%d %b %Y}</td>
    </tr></table></td></tr>
  {banner}
  <tr><td class="px" style="padding:22px 24px 0;border-top:4px solid {accent}">
    <div style="font-size:20px;font-weight:700;color:{_INK};margin:0 0 6px">{_esc(heading)}</div>
    <div style="font-size:14px;color:#475467">{summary}</div></td></tr>
  {body}
  <tr><td class="px" style="padding:20px 24px 22px;font-size:12px;color:{_MUTED}">{foot}</td></tr>
</table>
<!--[if mso]></td></tr></table><![endif]-->
</td></tr></table></body></html>"""


def _text_block(items: list[_Item], extra_label: str = "") -> list[str]:
    lines = []
    for source, title, *_ in _REGISTERS:
        part = sorted((i for i in items if i.source == source), key=lambda i: (i.days, i.position, i.person))
        if not part:
            continue
        lines += ["", f"{title.upper()} ({len(part)})"]
        for i in part:
            who = f"{i.position} - {i.person}" if source == R.SRC_EQ else f"{i.person} - {i.position}"
            lines.append(f"* {who}")
            lines.append(f"  {i.notice} | {'depart by' if i.departure else 'expires'} {i.expiry:%d %b %Y} ({_days_text(i.days)})"
                         + (f" | {extra_label} {i.extra}" if extra_label else ""))
            lines.append(f"  -> {i.action}")
    return lines


def _counts(items: list[_Item]) -> str:
    parts = []
    for source, _title, one, many in _REGISTERS:
        n = sum(i.source == source for i in items)
        if n:
            parts.append(f"{n} {one if n == 1 else many}")
    return ", ".join(parts[:-1]) + (" and " if len(parts) > 1 else "") + parts[-1]


def _soonest(items: list[_Item]) -> str:
    s = min(items, key=lambda i: i.days)
    if s.departure:
        verb = "was due to depart" if s.days < 0 else "must depart"
    else:
        verb = "expired" if s.days < 0 else "expires"
    return f"{s.who} {verb} {_days_text(s.days)} ({s.expiry:%d %b %Y})"


def build_email(alerts: list[DueAlert], today: date, escalation_note: str = "",
                client: str = "", test: bool = False) -> tuple[str, str, str]:
    """The reminder email to a client's Owners: every notice / countdown reminder due today."""
    items = [_Item(a.event.source, a.event.position, a.event.person, _KIND_SHORT.get(a.event.kind, a.event.kind),
                   a.expiry, (a.expiry - today).days, _action(a.event), departure=a.event.kind in R.DEPARTURE_KINDS)
             for a in alerts]
    n = len(items)
    parts = [f"{k} {s}" for s in R.SOURCES if (k := sum(i.source == s for i in items))]
    dates = "date" if any(i.departure for i in items) else "expiry"
    soonest = min(i.days for i in items)
    expired = sum(i.days < 0 for i in items)
    when = f"{expired} already {'overdue' if dates == 'date' else 'expired'}" if expired else f"next {dates} {_days_text(soonest).split(' (')[0]}"
    subject = (f"{'[TEST] ' if test else ''}Immigration Tracker{' · ' + client if client else ''}: "
               f"{' + '.join(parts)} notification{'s' if n != 1 else ''} ({when})")
    heading = f"{n} item{'s' if n != 1 else ''} need{'s' if n == 1 else ''} attention"
    summary = f"{_esc(_counts(items))}. Soonest: <b>{_esc(_soonest(items))}</b>."
    footer = ["EQ notices go out 12 months before EQ expiry (FMI approval + 2 years); CERPAC notices 4 months and "
              "1 month before CERPAC expiry. "
              + " ".join(f"{p.plural}: {p.notice_days} days before the expected departure (arrival + {p.stay_days} days), "
                         "or before expiry while unused." for p in R.PERMIT_TYPES), escalation_note,
              "Open Immigration Tracker to review or update these records."]
    body_html = _frame(client, heading, summary, _sections(items), footer, today, test=test)
    body_text = "\n".join(
        ([f"*** TEST EMAIL - sample only, nothing was marked as sent ***", ""] if test else [])
        + [f"Immigration Tracker{' - ' + client if client else ''} - {today:%d %b %Y}", heading,
           f"{_counts(items)}. Soonest: {_soonest(items)}."]
        + _text_block(items) + [""] + [f for f in footer if f])
    return subject, body_html, body_text


def escalation_note(days: dict[int, int]) -> str:
    steps = [f"a second reminder after {d} days" if s == 1 else f"escalation to the {STAGE_ROLE[s].lower()} after {d} days"
             for s, d in sorted(days.items()) if d > 0]
    if not steps:
        return ""
    return ("When you start on an item, open Immigration Tracker > Milestones, select it and click "
            "'Mark in progress' (or 'Mark done' when finished). Items left 'Not started' get "
            + ", then ".join(steps) + ".")


def build_escalation_email(items: list[Escalation], today: date, client: str = "",
                           test: bool = False) -> tuple[str, str, str]:
    """Follow-up to Owners (stage 1) or escalation to Managers / Partners (stages 2-3) for items nobody started."""
    stage = items[0].stage
    role = STAGE_ROLE[stage]
    n = len(items)
    longest = max(i.days_waiting for i in items)
    tag = f"{'[TEST] ' if test else ''}Immigration Tracker{' · ' + client if client else ''}"
    rows = [_Item(i.event.source, i.event.position, i.event.person,
                  _KIND_SHORT.get(i.event.kind, i.event.kind), i.expiry, (i.expiry - today).days,
                  _action(i.event), f"{i.days_waiting} days", i.event.kind in R.DEPARTURE_KINDS) for i in items]
    if stage == 1:
        subject = f"{tag}: reminder - {n} item{'s' if n != 1 else ''} still not started"
        heading = f"Reminder: {n} item{'s' if n != 1 else ''} still not started"
        intro = ("These were emailed to you and nobody has marked them 'In progress' or 'Done' in "
                 "Immigration Tracker yet.")
        accent = "#F79009"
    else:
        subject = (f"{tag}: ESCALATION to {role} - {n} item{'s' if n != 1 else ''} with no action "
                   f"for up to {longest} days")
        heading = f"Escalation: {n} item{'s' if n != 1 else ''} with no action for up to {longest} days"
        intro = (f"You are receiving this as {role}. The owners were notified but nobody has marked these "
                 "'In progress' or 'Done'. Please follow up with the team.")
        accent = "#D92D20"
    summary = f"{_esc(intro)}<br>Soonest: <b>{_esc(_soonest(rows))}</b>."
    how = ("To stop these emails, open Immigration Tracker > Milestones, select the item and click "
           "'Mark in progress' or 'Mark done'.")
    body_html = _frame(client, heading, summary, _sections(rows, "No action for"), [how], today, accent, test)
    body_text = "\n".join(
        (["*** TEST EMAIL - sample only, nothing was marked as sent ***", ""] if test else [])
        + [f"Immigration Tracker{' - ' + client if client else ''} - {today:%d %b %Y}", heading, intro,
           f"Soonest: {_soonest(rows)}."]
        + _text_block(rows, "no action for") + ["", how])
    return subject, body_html, body_text


# --- Test emails --------------------------------------------------------------
# Real reminder / escalation layouts built from the client's current records (made-up examples when there are
# none), sent to any address. Nothing is claimed in sent_alerts, so real reminders are unaffected.

TEST_EMAILS = {0: "Reminder notice (to Owners)", 1: "Second reminder (to Owners)",
               2: "Escalation to Manager", 3: "Escalation to Partner"}


def _sample_rank(e: R.Event, t: date) -> tuple:
    """Prefer the milestone a real email would carry: the expiry once it has passed, otherwise a notice."""
    expired = (e.anchor or e.when) < t
    wanted = e.kind in (R.EXPIRY_KINDS if expired else R.NOTICE_KINDS)
    return not wanted, abs((e.when - t).days)


def _sample_events(svc: TrackerService, limit: int = 6) -> list[R.Event]:
    """One milestone per upcoming or recent expiry (soonest first), preferring notices."""
    t = svc.today
    best: dict[tuple, R.Event] = {}
    for e in svc.events:
        expiry = e.anchor or e.when
        if not -60 <= (expiry - t).days <= 240 or e.kind == R.EV_HEADS_UP:
            continue
        k = (e.client_id, e.source, e.position, e.person, expiry)
        if k not in best or _sample_rank(e, t) < _sample_rank(best[k], t):
            best[k] = e
    events = sorted(best.values(), key=lambda e: (e.anchor or e.when, e.position))[:limit]
    if events:
        return events
    return [  # nothing coming up: made-up examples so the layout can still be checked
        R.Event(t + timedelta(days=-3), R.EV_EQ_NOTIFY, "SAMPLE EQ POSITION", "Sample Expat", R.SRC_EQ, 0,
                t + timedelta(days=365), "EQ expires in 12 months: start EQ renewal."),
        R.Event(t + timedelta(days=-2), R.EV_CERPAC_FINAL_NOTIFY, "SAMPLE EQ POSITION", "Sample Expat",
                R.SRC_CERPAC, 0, t + timedelta(days=28), "CERPAC expires in 1 month: confirm the renewal is filed."),
    ]


def build_test_email(db: Database, client_id: int | None, stage: int = 0,
                     today: date | None = None) -> tuple[str, str, str]:
    """A test email in the real layout: stage 0 = reminder notice, 1-3 = second reminder / escalations."""
    svc = TrackerService(db, today, client_id)
    t = svc.today
    client = svc.client_name(client_id) if client_id is not None else "All clients"
    events = _sample_events(svc)
    if stage == 0:
        alerts = [DueAlert(e, NOTICE_THRESHOLD, ((e.anchor or e.when) - t).days) for e in events]
        note = escalation_note(escalation_days(db)) if db.get_setting("escalate_enabled") == "1" else ""
        return build_email(alerts, t, note, client, test=True)
    waited = escalation_days(db).get(stage) or (3, 7, 14)[stage - 1]
    items = [Escalation(e, stage, t - timedelta(days=waited), waited, t) for e in events]
    return build_escalation_email(items, t, client, test=True)


def send_test_email(db: Database, client_id: int | None = None, to: list[str] | None = None, stage: int = 0,
                    today: date | None = None) -> list[str]:
    """Send a test email (real layout, marked TEST) to `to`, or to the client's active team. Returns recipients."""
    if not to:
        ids = [client_id] if client_id is not None else [c.id for c in db.clients()]
        to = sorted({u.email for cid in ids for u in db.client_users(cid, active_only=True)})
    if not to:
        raise DeliveryError("No active team members. Add them in Data & Settings → Clients, or type an address.")
    bad = [a for a in to if not valid_email(a)]
    if bad:
        raise DeliveryError(f"Not a valid email address: {', '.join(bad)}")
    subject, body_html, body_text = build_test_email(db, client_id, stage, today)
    send_email(db, to, subject, body_html, body_text)
    return to


# --- Secrets ----------------------------------------------------------------

def protect(secret: str) -> str:
    """Encrypt with Windows DPAPI (current user only)."""
    if not secret:
        return ""
    import win32crypt
    return base64.b64encode(win32crypt.CryptProtectData(secret.encode(), None, None, None, None, 0)).decode()


def unprotect(blob: str) -> str:
    if not blob:
        return ""
    import win32crypt
    return win32crypt.CryptUnprotectData(base64.b64decode(blob), None, None, None, 0)[1].decode()


# --- Delivery -------------------------------------------------------------------

class DeliveryError(Exception):
    pass


def send_email(db: Database, to: list[str], subject: str, body_html: str, body_text: str,
               cc: list[str] | None = None) -> None:
    if not to:
        raise DeliveryError("There are no active recipients. Add at least one team member with an email address.")
    cc = [c for c in (cc or []) if c.lower() not in {t.lower() for t in to}]
    method = db.get_setting("notify_method")
    if method == "smtp":
        _send_smtp(db, to, subject, body_html, body_text, cc)
    else:
        _send_outlook(to, subject, body_html, cc)


def _send_outlook(to: list[str], subject: str, body_html: str, cc: list[str] | None = None) -> None:
    try:
        import pythoncom
        import win32com.client
        pythoncom.CoInitialize()
        try:
            outlook = win32com.client.Dispatch("Outlook.Application")
            mail = outlook.CreateItem(0)
            mail.To = "; ".join(to)
            if cc:
                mail.CC = "; ".join(cc)
            mail.Subject = subject
            mail.HTMLBody = body_html
            mail.Send()
        finally:
            pythoncom.CoUninitialize()
    except ImportError as exc:
        raise DeliveryError("Outlook integration is not available on this PC. Use an SMTP server instead.") from exc
    except Exception as exc:
        raise DeliveryError("Outlook could not send the email. Open Outlook once, make sure you are signed in, "
                            f"then try again (or switch to SMTP).\n\nDetails: {exc}") from exc


def _send_smtp(db: Database, to: list[str], subject: str, body_html: str, body_text: str,
               cc: list[str] | None = None) -> None:
    host = db.get_setting("smtp_host").strip()
    sender = db.get_setting("smtp_from").strip() or db.get_setting("smtp_user").strip()
    if not host or not sender:
        raise DeliveryError("Enter the SMTP host and a sender (From) address in Notifications → Delivery.")
    try:
        port = int(db.get_setting("smtp_port") or 587)
    except ValueError:
        raise DeliveryError("The SMTP port is not a number. Check Notifications → Delivery.") from None
    security = db.get_setting("smtp_security")
    user = db.get_setting("smtp_user").strip()
    password = ""
    if user:
        try:
            password = unprotect(db.get_setting("smtp_password"))
        except Exception as exc:  # DPAPI: saved by another Windows user or on another PC
            raise DeliveryError("The saved SMTP password can't be read on this PC or Windows account. "
                                "Enter it again in Notifications → Delivery and save.") from exc
    msg = EmailMessage()
    msg["Subject"], msg["From"], msg["To"] = subject, sender, ", ".join(to)
    if cc:
        msg["Cc"] = ", ".join(cc)
    msg.set_content(body_text)
    msg.add_alternative(body_html, subtype="html")
    ctx = ssl.create_default_context()
    try:
        if security == "ssl":
            server = smtplib.SMTP_SSL(host, port, context=ctx, timeout=30)
        else:
            server = smtplib.SMTP(host, port, timeout=30)
            if security == "starttls":
                server.starttls(context=ctx)
        with server:
            if user:
                server.login(user, password)
            server.send_message(msg)
    except smtplib.SMTPAuthenticationError as exc:
        raise DeliveryError("The SMTP server rejected the username or password.") from exc
    except (OSError, smtplib.SMTPException) as exc:
        raise DeliveryError(f"Could not send through the SMTP server ({host}:{port}): {exc}") from exc


# --- Run ----------------------------------------------------------------------------

@dataclass
class RunResult:
    sent: int = 0
    recipients: list[str] = field(default_factory=list)
    escalated: int = 0
    error: str = ""
    skipped_reason: str = ""
    warnings: list[str] = field(default_factory=list)

    def summary(self) -> str:
        if self.error:
            return f"Failed: {self.error}"
        if self.skipped_reason:
            return self.skipped_reason
        parts = []
        if self.sent:
            parts.append(f"Sent {self.sent} reminder(s) to {len(self.recipients)} recipient(s).")
        if self.escalated:
            parts.append(f"Sent {self.escalated} follow-up/escalation(s).")
        parts += self.warnings
        return " ".join(parts) or "No reminders due."


def _done_matters(db: Database) -> set[str]:
    return {m for m, s in db.matter_statuses().items() if s == STATUS_DONE}


def pending_alerts(db: Database, svc: TrackerService) -> list[DueAlert]:
    kinds = {k.strip() for k in db.get_setting("notify_kinds").split(",") if k.strip()}
    return due_alerts(svc.events, svc.today, parse_thresholds(db.get_setting("notify_thresholds")),
                      kinds, db.sent_alert_keys(), _done_matters(db))


def pending_escalations(db: Database, svc: TrackerService) -> list[Escalation]:
    if db.get_setting("escalate_enabled") != "1":
        return []
    since = db.get_setting("escalate_since")
    return due_escalations(svc.events, db.sent_alert_times(), db.matter_statuses(), svc.today,
                           escalation_days(db), date.fromisoformat(since) if since else None)


def _team(db: Database, client_id: int | None, role: str) -> list[str]:
    if client_id is None:
        return []
    return [u.email for u in db.client_users(client_id, active_only=True) if u.role == role]


def _row(item, recipients: list[str], now: str) -> dict:
    e = item.event
    return {"event_key": item.key, "threshold": item.threshold, "kind": e.kind, "position": e.position,
            "person": e.person, "due_date": (item.expiry if item.threshold < 0 else e.when).isoformat(),
            "sent_at": now, "recipients": "; ".join(recipients), "client_id": e.client_id}


def _deliver(db: Database, items: list, to: list[str], cc: list[str], build, now: str) -> tuple[int, str]:
    """Claim, send, and release on failure. Returns (number sent, error)."""
    rows = [_row(i, to + cc, now) for i in items]
    claimed = {(r["event_key"], r["threshold"]) for r in db.claim_alerts(rows)}
    items = [i for i in items if (i.key, i.threshold) in claimed]
    if not items:
        return 0, ""
    subject, body_html, body_text = build(items)
    try:
        send_email(db, to, subject, body_html, body_text, cc)
    except DeliveryError as exc:
        db.release_alerts([r for r in rows if (r["event_key"], r["threshold"]) in claimed])
        return 0, str(exc)
    return len(items), ""


def run_alerts(db: Database, svc: TrackerService, require_enabled: bool = True) -> RunResult:
    """Send every client's due reminders and escalations to that client's own team (same rules for all)."""
    res = RunResult()
    if require_enabled and db.get_setting("notify_enabled") != "1":
        res.skipped_reason = "Automatic alerts are turned off."
        return res
    full = TrackerService(db, svc._today)  # every active client, whichever client the screen is showing
    # Stamp with the app's date so escalation waiting time is counted on the same calendar as 'today'.
    now = datetime.combine(full.today, datetime.now().time()).isoformat(timespec="seconds")
    alerts_all, esc_all = pending_alerts(db, full), pending_escalations(db, full)
    # Shared tracker: only the client's reminder-sender laptop emails it, so nobody gets the same email twice.
    from .shared import may_send  # imported here: shared imports this module
    allowed = {cid: may_send(db, cid) for cid in {x.event.client_id for x in [*alerts_all, *esc_all]}}
    alerts_all = [a for a in alerts_all if allowed[a.event.client_id]]
    esc_all = [x for x in esc_all if allowed[x.event.client_id]]
    note = escalation_note(escalation_days(db)) if db.get_setting("escalate_enabled") == "1" else ""
    recipients: set[str] = set()
    for cid in sorted({a.event.client_id for a in alerts_all} | {x.event.client_id for x in esc_all},
                      key=lambda c: (c is None, c or 0)):
        name = full.client_name(cid) or "Unassigned records"
        owners, managers, partners = (_team(db, cid, r) for r in ROLES)
        alerts = [a for a in alerts_all if a.event.client_id == cid]
        if alerts and not owners:
            res.warnings.append(f"{name}: {len(alerts)} reminder(s) are due but there is no active Owner. "
                                "Add one in Data & Settings → Clients.")
        elif alerts:
            n, res.error = _deliver(db, alerts, owners, [],
                                    lambda items: build_email(items, full.today, note, name), now)
            res.sent += n
            if n:
                recipients.update(owners)
            if res.error:
                break
        targets = {1: (owners, []), 2: (managers, owners), 3: (partners, owners + managers)}
        for stage in (1, 2, 3):
            items = [x for x in esc_all if x.stage == stage and x.event.client_id == cid]
            if not items:
                continue
            to, cc = targets[stage]
            if not to:  # left pending, so it goes out once someone with this role is added
                res.warnings.append(f"{name}: {len(items)} item(s) need escalation to a {STAGE_ROLE[stage]}, but "
                                    f"no active {STAGE_ROLE[stage]} is on the client's team.")
                continue
            n, res.error = _deliver(db, items, to, cc,
                                    lambda its: build_escalation_email(its, full.today, name), now)
            res.escalated += n
            if res.error:
                break
        if res.error:
            break
    res.recipients = sorted(recipients)
    db.set_setting("notify_last_run", datetime.now().isoformat(timespec="seconds"))
    db.set_setting("notify_last_result", res.summary())
    log.info(res.summary())
    return res


# --- Windows Task Scheduler ---------------------------------------------------

def _launch_command() -> tuple[str, str]:
    if getattr(sys, "frozen", False):
        return sys.executable, "--send-alerts"
    pythonw = Path(sys.executable).with_name("pythonw.exe")
    exe = str(pythonw if pythonw.exists() else sys.executable)
    script = Path(__file__).resolve().parent.parent / "main.py"
    return exe, f'"{script}" --send-alerts'


def install_scheduled_task(at: str = "08:00") -> None:
    """Daily run at `at`, at logon, and catch-up when the PC was off (StartWhenAvailable)."""
    exe, args = _launch_command()
    user = f"{os.environ.get('USERDOMAIN', '')}\\{os.environ.get('USERNAME', '')}".lstrip("\\")
    start = (datetime.now() + timedelta(days=1)).strftime("%Y-%m-%d") + f"T{at}:00"
    xml = f"""<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo><Description>Sends Immigration Tracker EQ, CERPAC, TWP and business visa notifications.</Description></RegistrationInfo>
  <Triggers>
    <CalendarTrigger><StartBoundary>{start}</StartBoundary><ScheduleByDay><DaysInterval>1</DaysInterval></ScheduleByDay></CalendarTrigger>
    <LogonTrigger><UserId>{xml_escape(user)}</UserId><Delay>PT5M</Delay></LogonTrigger>
  </Triggers>
  <Principals><Principal id="Author"><UserId>{xml_escape(user)}</UserId><LogonType>InteractiveToken</LogonType><RunLevel>LeastPrivilege</RunLevel></Principal></Principals>
  <Settings>
    <StartWhenAvailable>true</StartWhenAvailable>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <ExecutionTimeLimit>PT10M</ExecutionTimeLimit>
  </Settings>
  <Actions Context="Author"><Exec><Command>{xml_escape(exe)}</Command><Arguments>{xml_escape(args)}</Arguments></Exec></Actions>
</Task>"""
    fd, path = tempfile.mkstemp(suffix=".xml")
    os.close(fd)
    try:
        Path(path).write_text(xml, encoding="utf-16")
        _schtasks(["/Create", "/TN", TASK_NAME, "/XML", path, "/F"])
    finally:
        Path(path).unlink(missing_ok=True)


def remove_scheduled_task() -> None:
    _schtasks(["/Delete", "/TN", TASK_NAME, "/F"])


def scheduled_task_installed() -> bool:
    try:
        _schtasks(["/Query", "/TN", TASK_NAME])
        return True
    except DeliveryError:
        return False


def _schtasks(args: list[str]) -> str:
    proc = subprocess.run(["schtasks", *args], capture_output=True, text=True,
                          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if proc.returncode != 0:
        raise DeliveryError((proc.stderr or proc.stdout).strip() or "schtasks failed")
    return proc.stdout


def setup_file_logging() -> None:
    from .db import default_db_path
    logging.basicConfig(filename=str(default_db_path().with_name("alerts.log")), level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")
