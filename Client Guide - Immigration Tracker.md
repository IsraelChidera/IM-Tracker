# Immigration Tracker — Client Guide

Immigration Tracker replaces the *Expatriate Quota & CERPAC Tracker* Excel workbook with a desktop app. It tracks four registers for each of your clients: **EQ (Expatriate Quota) positions**, **CERPACs** (one per expat, linked to the EQ position the expat holds), **TWPs** (Temporary Work Permits) and **business visas**. A client's records can be kept on one laptop, or in a **shared tracker** on OneDrive that the whole team uses (section 7). It calculates every expiry, blackout and renewal date automatically, shows them on a dashboard, and emails reminders before things expire.

---

## 1. What you receive

A zip file containing:

| Item | Purpose |
|---|---|
| `ImmigrationTracker.exe` | The application |
| `_internal\` folder | Files the app needs — keep it next to the `.exe` |

**Requirements:** Windows 10/11. No Python, Excel or admin rights needed. Microsoft Outlook is only needed if you want email reminders sent through Outlook.

## 2. Install

1. Unzip to a permanent location, e.g. `C:\Users\<you>\Apps\ImmigrationTracker\` (avoid the Downloads folder).
2. Double-click `ImmigrationTracker.exe`.
3. If Windows shows **"Windows protected your PC"**, click **More info → Run anyway** (the app is not code-signed).
4. Optional: right-click the `.exe` → **Send to → Desktop (create shortcut)**.

> Do not move the `.exe` away from the `_internal` folder — the app will not start without it.

## 3. First-time setup

The first time you open the app, the dashboard shows three set-up steps with a button for each.

1. **Add your client.** **Data & Settings → Clients → + New client**, then add its team: an **Owner** (receives every reminder) and any **Managers** and **Partners** (for escalations).
2. **Import your Excel tracker.** **Data & Settings → Import & backups → Choose workbook…** and select your *Expatriate Quota & CERPAC Tracker* `.xlsx` file. The app reads the *EQ & CERPAC Tracker*, *TWP* and *Business Visa* sheets (other sheets are ignored), shows how many records it found and asks you to confirm. Each row becomes an EQ position; the expat on the row (unless *Vacant*) becomes a CERPAC linked to that position. If some rows have missing, unreadable or unusual dates (for example 1926 instead of 2026), click **Show Details** to see exactly which rows to check.
3. **Set up email notifications** (section 5).

After this, **the app is your tracker**: you no longer need to maintain the Excel file.

**Tip:** if the workbook is saved next to the `.exe` with its original name, the app imports it automatically the first time it opens.

> If a record was imported without a required date (first grant, FMI approval or expiry), its edit form shows that date as **Not set**. Tick **Set** and pick the real date before saving; the app never fills in a date for you.

## 4. Everyday use

| Page | What it's for |
|---|---|
| **Dashboard** | A report in the style of Power BI. Use the **Type** slicer (All / EQ / CERPAC / TWP / Business visa) and the **milestone window** to filter it. It shows headline cards, expiry and status charts, and tiles grouped into **EQ positions** and **CERPAC** (e.g. *EQ notification due*, *EQ in blackout*, *Expired EQs*, *Final-term EQs*, *CERPAC 4-month / 1-month notice*). **Click any card, tile, slice or bar** to open the matching filtered list. Below: **Action required** (each record with *why it is flagged* and the *next step*; double-click or press Enter to open it) and **Upcoming milestones**. On a smaller window the dashboard rearranges itself into fewer columns. |
| **EQ Positions** | All EQ positions with EQ status, Renewal, the expat holding it (*Vacant* if none), that expat's **CERPAC expiry** (red once passed), EQ expiry, EQ notification, blackout and lifespan end. Filter by **EQ status** (including **Vacant** and **Filled**), **Renewal**, the **year** and **month** of the EQ expiry, and **upcoming expiry** (*Already expired*, or expiring within 30 / 60 / 90 days, 6 or 12 months). Filters combine, e.g. 2027 + March. The search box above the table finds an EQ position or expat by name. **Update FMI approval…** sets a new FMI approval date for the selected rows at once (EQ expiry and notices recalculate). |
| **CERPAC** | One record per expat: name, the EQ position they hold, CERPAC expiry, days left, CERPAC status and both CERPAC notice dates, plus the status, expiry and blackout date of their EQ position (a CERPAC can't be renewed on an EQ in blackout or expired). Filter by CERPAC status, EQ status, the **year** and **month** of the CERPAC expiry and **upcoming expiry**; search by expat name or EQ position. Add, edit or delete CERPACs here; to move an expat to another position, edit the CERPAC and choose the new **EQ position held**. Deleting an EQ position keeps its CERPAC (shown as *No EQ position*); deleting a CERPAC makes its position vacant. |
| **TWP** and **Business Visa** | One register each: expat, approval / issue date, expiry, arrival, **expected departure** (TWP: arrival + 90 days; business visa: arrival + 30 days), days left, notice date and status. **Date check** shows *Expires before departure* when the document runs out before the expected departure. When an expat has left, select them and click **Record departure…**: reminders stop and they show as *Departed*. Filter by status, expiry year / month, upcoming expiry and upcoming departure. |
| **Milestones** | Every EQ, CERPAC, TWP and business visa milestone with its date, **Action** status (*Not started*, *In progress*, *Done*), expiry date, state (*Upcoming*, *Due now*, *Expired*, *Passed*) and a plain-English description. **Mark in progress / Mark done** stop escalation emails (see section 5). Double-click a milestone to open its record. |
| **Activity History** | Read-only record of **every** change, newest first: records added, edited (old and new value of each field) and deleted, FMI updates, imports, action status changes, client and team changes, business-rule changes and restores, with who made them and when. Search by position, field, value, action or user; filter by type. |
| **Data & Settings** | **Clients** (clients and their teams; archive or restore clients), **Notifications** (who receives each client's reminders, delivery by Outlook or SMTP, the reminder schedule and escalation; see section 5), **Import & backups** (import / export Excel, back up now, restore previous data), **Reminder rules** (a summary of every email the app sends, to whom and when), **Preferences** (theme, dashboard milestone window, **maximum EQ lifespan**, **dashboard cards**) and **Business rules**. |

Dates and statuses recalculate automatically every day, so nothing needs refreshing. Press **F5** to refresh straight away if you like.

### Dashboard cards

| View | Cards shown |
|---|---|
| **All**, **EQ**, **CERPAC** | By default: *Records tracked*, *Action required*, *Milestones in window*, *Vacant* (EQ positions without an expat) and *On track*. *Expired / overstay* is off by default. Choose your own in **Data & Settings → Preferences → Dashboard cards**: tick a card to show it, untick it to hide it. At least one card stays on. |
| **TWP**, **Business visa** | Always: *Records tracked*, *Action required*, *Expired / overstay*, *Milestones in window*, *In country* and *On track*. |

The remaining cards always fill the row evenly. Click a card to open the matching list (for example *Vacant* opens the vacant EQ positions).

### Working faster

| Keys | Action |
|---|---|
| **Ctrl+1 … Ctrl+8** | Open the pages in the order shown in the sidebar |
| **Ctrl+F** | Jump to the search box of the current table |
| **Ctrl+N** | Add a record (on the EQ Positions, CERPAC, TWP or Business Visa page) |
| **Enter** / double-click | Open the selected record |
| **Delete** | Delete the selected records (you are asked to confirm) |
| **F5** | Refresh |

Edit, Delete and the other buttons that act on selected rows are greyed out until you select at least one row. Confirmations ("Saved", "2 records deleted") appear briefly in the bar at the bottom of the window.

### Rules used

| Item | Rule |
|---|---|
| EQ expiry | Most recent FMI approval + 2 years (update the FMI approval date in the app when a renewal is approved). Positions ticked **Expires the day before the 2-year anniversary** expire one day earlier |
| EQ notification | 12 months before EQ expiry |
| EQ status | *On Track* → *EQ Notify* (from 12 months before expiry) → *Heads-up* (8 months: blackout in 2 months) → *EQ Blackout* (6 months) → *EQ Expired* |
| EQ blackout | Closes 6 months before EQ expiry (no new expat or CERPAC renewal on that EQ) |
| CERPAC notifications | 4 months and 1 month before CERPAC expiry |
| TWP | Expected departure = arrival + 90 days; notice 30 days before it, or 30 days before expiry while no arrival is recorded |
| Business visa | Expected departure = arrival + 30 days; notice 14 days before it, or 14 days before expiry while no arrival is recorded |
| Overstay | Expected departure has passed and no actual departure is recorded |
| Lifespan end | First grant + maximum EQ lifespan (default 4 years, changeable in **Data & Settings → Preferences**) |

**Renewal column:** *Renewable* · *Final term* (still active, but cannot be renewed once it expires) · *Expired – renewable* · *Expired – non-renewable* (cannot be renewed).

**Status colours:** green = on track / valid · amber = EQ notify / 4-month notice · orange = EQ blackout / 1-month notice / due now · red = expired · purple = final term · grey = vacant / not set.

## 5. Email notifications, recipients and escalation

### What gets sent

**Notices** are sent **once**, when the notice date is reached: **EQ notification 12 months** before EQ expiry, **CERPAC notifications 4 months and 1 month** before CERPAC expiry, and **TWP (30 days) and business visa (14 days)** notices before the expected departure (or before expiry while unused). If the PC was off, the notice still goes out until the expiry date; a CERPAC 1-month notice replaces a 4-month notice that was never sent. Optional **countdown reminders** (default 7, 3 and 1 days before) can be ticked for expiry and blackout dates.

**When the first notice goes out (always to the Owner first):**

| Register | First notice | Counted from |
|---|---|---|
| **EQ** | 12 months before | EQ expiry |
| **CERPAC** | 4 months before, and again 1 month before | CERPAC expiry |
| **TWP** | 30 days before | Expected departure (arrival + 90 days); expiry if no arrival is recorded yet |
| **Business visa** | 14 days before | Expected departure (arrival + 30 days); expiry if no arrival is recorded yet |

If a TWP or business visa expires before the expected departure, the app warns about both dates.

If nobody acts on an item, the app **follows up and escalates** automatically, as described below.

**In short:** the notice always goes to the **Owner**, who informs the expat (or whoever is involved) and marks the item **In progress** or **Done** in the app. If the Owner doesn't, the **Manager** is emailed, so they can follow up with the Owner. If the item is still untouched, the **Partner** gets an escalation.

> **Example (TWP):** an expat arrives on 1 March, so the expected departure is 30 May. On **30 April** the Owner gets the notice. If the item is still *Not started*: the Owner gets a second reminder on **3 May**, the Manager is emailed on **7 May** and the Partner on **14 May**. Countdown reminders follow on 23, 27 and 29 May until the item is marked *Done*.

### Who receives what: roles

Each client's reminders go to **that client's own team**. Every team member has a role:

| Role | Who | Receives |
|---|---|---|
| **Owner** | The team member(s) who do the work | Every notice and reminder, plus a second reminder if they haven't started |
| **Manager** | Their manager | Escalations only. The Owners are copied |
| **Partner** | The responsible partner or director | Final escalations only. The Owners and Managers are copied |

You can have several people in each role. Everyone in a role gets that role's emails.

### Add or change team members

1. Open **Data & Settings → Clients** (or click **Manage team…** on **Data & Settings → Notifications**) and choose the client.
2. Click **+ Add team member**, enter the **email address** and, optionally, the **name**, and pick the **role**: *Owner*, *Manager* or *Partner*.
3. To change someone's name or role, double-click them (or select them and click **Edit**).
4. To stop emails to someone for a while (e.g. during leave), edit them and untick **Active**. **Remove** deletes them from the team.

> Every client needs at least one active **Owner**, or its reminders can't be sent; the app warns you on the Clients tab and the Notifications tab. Add at least one **Manager** and one **Partner** if you want escalation to work. If an item needs escalating and nobody has that role, the app shows a warning in **Last check**. The escalation is held back and goes out as soon as someone with that role is added.

### How escalation works

After the first email about an item, the app checks every day whether someone has marked it **In progress** or **Done**. If it is still **Not started**:

| Days after the first email | Email goes to | Copied to |
|---|---|---|
| **3 days** | Owners: *second reminder* | — |
| **7 days** | **Manager**: *escalation* | Owners |
| **14 days** | **Partner**: *escalation* | Owners and Managers |

- Each step is sent **once**. If the PC was off, only the latest step reached is sent, never a backlog.
- Emails sent **before** escalation was installed only count from the day you installed it. Old notices don't jump straight to the partner.
- An "item" is one expiry of one position and expat. Renewing the expiry date starts a fresh cycle.

**Change the timing:** on **Notifications → Reminder schedule → Escalation**, set the days for **Owners again after**, **Manager after** and **Partner after**, then click **Save settings**. Set a step to **Off** to skip it. Untick **Escalate items still 'Not started'…** to turn escalation off completely. Each step must come after the previous one.

### Stop the reminders: mark items on the Milestones page

> **Shared tracker clients** (section 7): set the **Action status** column in the shared Excel workbook instead. The Milestones page then shows it, and the buttons below are switched off.

Escalation only happens when nobody records that work has started. When you pick up an item:

1. Open **Milestones** and find the item. Use the **All actions** filter to show only *Not started* items.
2. Select it (Ctrl+click to select several).
3. Click:
   - **Mark in progress**: you are working on it. **No more escalation.** The normal notices still arrive as deadlines get closer.
   - **Mark done**: finished. **All emails for that item stop.**
   - **Reset**: back to *Not started*, e.g. if it was marked by mistake.

The status applies to every milestone for the same expiry. Every status change is recorded in **Activity History** with who changed it and when.

> When a renewal is approved, also update the date (e.g. **Update FMI approval…** or the CERPAC expiry). The new expiry date then gets its own notices and escalation in due course.

### Delivery and first-time setup

1. Add each client's team as above.
2. Open **Data & Settings → Notifications**. **Delivery:** choose **Outlook** (sends from the Outlook account on this PC) or **SMTP server** (enter host, port, username, password and from address; the password is stored encrypted for your Windows account only).
3. Tick **Send notification emails automatically**, choose the notices / countdown reminders, check the **Escalation** days → **Save settings**.
4. Click **Send test email…**. Choose which email to test (*Reminder notice*, *Second reminder*, *Escalation to Manager* or *Escalation to Partner*) and who receives it (pre-filled with the client's active team; type any addresses, separated by commas). The window previews the email exactly as it will be sent, built from the client's current records (or examples when nothing is coming up); **Open in browser** shows it full size. Click **Send test email**: it arrives marked **[TEST]**, and nothing is recorded as sent, so real reminders are not affected. Sending happens in the background, so you can keep working.
5. Click **Install background check** so emails go out even when the app is closed (runs daily at 08:00 and shortly after you sign in; catches up if the PC was off).

**Data & Settings → Reminder rules** lists every email the app can send, when it goes out, who receives it and who is copied, and whether it is currently **On** or **Off**.

Each email opens with how many items need attention and the soonest expiry, then one short table per register (EQ positions, CERPACs, TWPs, business visas), soonest first. Every row shows the position, the expat, the notice, the expiry date with a coloured marker (red: expired or within a month; orange: within 4 months), and the next step underneath. Escalation emails also show how long each item has had no action. The layout fits Outlook, webmail and phones. **Due now** lists what the next check will send, including follow-ups and escalations. The **Sent log** lists everything already sent, with *Sent as* showing *Notice*, *Second reminder (Owner)*, *Escalation to Manager* or *Escalation to Partner*.

> Reminders need the PC to be on and the user signed in. If Outlook blocks automated sending under company policy, switch to **SMTP**.

## 6. Importing again, backups and recovery

You can import a workbook again at any time, for example an updated tracker from a colleague. The app compares the file with what it already holds and shows you what will change before anything is saved:

| Result | Meaning |
|---|---|
| **New** | In the file but not in the app — it will be added |
| **Updated** | In both, with different values — the file's values are applied (click **Show Details** to see each change) |
| **Unchanged** | Identical — nothing happens |
| **Not in this file** | Only in the app (e.g. added in the app since the last import) |

Then choose:

- **Update and add** (recommended) — applies the changes and adds new records. Records that are only in the app are **kept**.
- **Replace** — the same, but records that are not in the file are **removed** (you are asked to confirm).
- **Cancel** — nothing is changed.

Good to know:

- EQ positions are matched by **S/N and title**, or by title alone if the S/N was renumbered. CERPACs are matched by **expat name**, so an expat who moved to another position keeps their CERPAC record and it is relinked.
- **Nothing is duplicated**. Importing the same file twice says *Already up to date*.
- A **blank date** in the file never erases a date already in the app. A **blank or *Vacant* expat** means the position is now vacant: a CERPAC that was on it is unlinked (and kept, unless you choose *Replace*).
- Notes added in the app are kept (and are included when you export to Excel).
- TWPs and business visas are matched by **expat name** and approval / issue date. A new approval / issue date is treated as a new document, so the old dates are not carried over. If the file has no TWP or Business Visa sheet, that register is left untouched.
- Only the *EQ & CERPAC Tracker*, *TWP* and *Business Visa* sheets are read; other sheets are ignored.
- Notices already emailed are **not sent again** after an import.
- Every import and every changed field is listed in **Activity History**.
- If the file isn't a tracker, is damaged, password-protected, or missing required columns, the app explains what's wrong and **your current data is left untouched**.
- **Export workbook…** creates an Excel copy (original layout with live formulas) for sharing, reporting or archiving, plus **CERPAC**, **TWP** and **Business Visa** sheets.

### Backups and undo

A backup of all clients is saved **automatically**: once a day when the app opens, and before every import, delete and restore. You can also click **Back up now** (**Data & Settings → Import & backups**). The latest 20 are kept.

To undo a change: **Data & Settings → Import & backups → Restore previous data…** and pick the backup by date and time. The current data is backed up first, so you can switch back.

**Archiving a client** hides it, its records and its reminders, but deletes nothing. Bring it back with **Data & Settings → Clients → Archived clients…**.

## 7. Shared tracker: one central workbook for the whole team (OneDrive)

Without a shared tracker, each laptop keeps its own copy of the data. With one, **a single Excel workbook in a shared OneDrive folder is the central database** for a client. Everyone works from the same records and sees the same dates and statuses, and one set of reminder emails goes out. It is free and uses only your organisation's OneDrive and Excel.

### How it works

```
              Shared OneDrive folder (your organisation)
              └── Immigration Tracker - <Client>.xlsx    ← the single source of truth
                       ▲                                   │ OneDrive syncs it to every laptop
   Editors ────────────┘ edit in Excel                     ▼
   (several at once is fine)               Immigration Tracker app on each laptop
                                           reads the workbook: dashboard, milestones, charts
                                           + ONE laptop sends the reminder emails
```

- **The workbook is the database.** Records are added, changed and removed **in Excel**, desktop or browser. The app never writes to the workbook.
- **The app updates itself.** Every app checks the workbook every 30 seconds and picks up changes once OneDrive has synced them, usually within a minute. The record pages show *Last updated …*. **Update now** (Data & Settings → Import & backups) reads it straight away.
- **The app is read-only for a shared client.** Add, Edit, Delete, Update FMI approval, Record departure and Mark in progress / done show *Change this in the shared tracker*, with a button that opens the workbook.
- **Several people can edit at the same time.** Excel's co-authoring (AutoSave) merges everyone's changes and shows who is editing where. If two people change the *same cell* at the same moment, the last change wins.
- **Nothing is lost.** OneDrive keeps every version of the workbook (**Version history**), the app keeps its daily backups, and every change the app picks up is listed in **Activity History** as *Updated by import (shared tracker)*.

### Who can edit and who can only view

This is set by sharing the **OneDrive folder**, not in the app:

| Access | Give it to | They can |
|---|---|---|
| **Can edit** | People who update records (usually the Owners) | Edit the workbook in Excel and use the app |
| **Can view** | Managers, Partners, anyone who only needs to look | Open the workbook read-only and use the app (dashboard, filters, charts, exports) |

To change access later: in OneDrive, right-click the folder → **Manage access**.

### Set it up (once, by one person)

1. In the app, choose the client in the sidebar and check its records are up to date.
2. In File Explorer, create a folder in your **organisation's OneDrive**, for example `OneDrive - <Company>\Immigration Tracker - <Client>`.
3. **Data & Settings → Import & backups → Shared tracker → Create shared tracker…** and save the workbook in that folder. The app writes the client's records into it and connects the client to it.
4. Share the **folder**: right-click it → **Share**, then give **Can edit** or **Can view** as in the table above.
5. This laptop becomes the one that **sends the reminder emails** for the client (see *Who sends the reminders* below). Make sure its **Notifications** settings, including the client's team, are complete.

### Join it (everyone else)

1. Open the shared folder from the sharing email, or in OneDrive on the web under **Shared**, and click **Add shortcut to My files**. The folder now syncs to your laptop.
2. In File Explorer, right-click the folder → **Always keep on this device**, so the app can always read the latest version.
3. In the app: add the client if you don't have it yet (**Data & Settings → Clients → + New client**), choose it in the sidebar, then **Data & Settings → Import & backups → Use a shared tracker…** and pick the workbook in that folder.
4. The app shows what the workbook contains and asks you to confirm. From then on, the client's records come from the workbook. Any records you had for that client in the app are replaced, after a backup.

### Everyday use

| To… | Do this in the workbook |
|---|---|
| Add a record | Type it in the next blank row of the right sheet. The blank rows already have the formulas, so dates calculate as you type. |
| Change a record | Change the cell. Dates must be real dates, e.g. `15/03/2027`; Excel rejects anything else. |
| Remove a record | Delete the row, or clear its name / title. |
| Record that an expat left (TWP / business visa) | Type the date in **Actual departure**. |
| Show you are handling an item | Set **Action status** to *In progress* (stops escalation), or *Done* when finished (stops all emails for it). |
| Add an expat without an EQ position, or a second expat on a position | Use the **Other CERPACs** sheet. Type the EQ position title exactly as on the EQ & CERPAC sheet to link it, or leave it blank. |

The workbook has these sheets:

| Sheet | Contents | Action status columns |
|---|---|---|
| **EQ & CERPAC Tracker** | One row per EQ position and the expat holding it, with **NOTES** (EQ) and **CERPAC NOTES** | **EQ ACTION STATUS** and **CERPAC ACTION STATUS** |
| **Other CERPACs** | CERPACs not on the EQ & CERPAC sheet | **CERPAC ACTION STATUS** |
| **TWP** | Temporary Work Permits | **ACTION STATUS** |
| **Business Visa** | Business visas | **ACTION STATUS** |

**Action status in the shared tracker** works exactly like *Mark in progress / Mark done* (section 5). The Owner gets the notice, informs the expat, then sets the status in Excel. If it stays blank or *Not started*, the Manager and then the Partner are emailed as usual.

> **After a renewal, reset the status.** When you type a new expiry, FMI approval or arrival date, set the row's Action status back to *Not started*, then update it as you work on the new expiry. If a row still says *Done* from the old expiry, the app does **not** apply it to the new one, so reminders for the new date are never silenced by mistake. The app lists such rows under **Rows to check**.

**The header rows are protected**, so columns can't be renamed, moved or deleted by accident; the app needs them as they are. Everything below the headers can be edited, sorted and filtered. There is no password: someone who really needs to change the layout can use **Review → Unprotect Sheet**, but the column headers must stay the same.

### Who sends the reminders

For a shared client, **only one laptop sends the reminder and escalation emails**, so nobody gets the same email twice. That laptop is named in a small file next to the workbook (`… - reminder sender.txt`; don't edit or delete it). **Data & Settings → Import & backups → Shared tracker** shows which laptop it is.

- The person who creates the shared tracker becomes the sender.
- To move it, for example to a laptop that is on every day, click **Send reminders from this laptop** on the new laptop.
- The sending laptop needs the client's team (Owners, Managers, Partners), the email delivery settings and **Send notification emails automatically** set up in **Notifications**. Other laptops don't send anything for that client.
- Before every reminder check, the sender reads the latest workbook, so emails follow what the team has entered.

### Safety checks

- **Big deletions are held.** If the workbook suddenly has fewer than half of the client's records (for example rows deleted by mistake), the app keeps its current data and shows a warning. Either restore the workbook in OneDrive (**right-click → Version history**), or click **Apply removal** if it was intended.
- **Missing or locked workbook.** If the workbook can't be read (OneDrive not running, folder moved, file being synced), the app keeps showing the last data it read and says so on the record pages. It tries again automatically.
- **Rows to check.** Missing or unusual values in the workbook are listed under **Data & Settings → Import & backups → Rows to check…**. They are used as they are; fix them in Excel.
- **Stop sharing** disconnects a client on this laptop only. The app keeps the last data it read, and the workbook and other people's apps are not affected.

> Don't rename or move the workbook or its folder after people have joined; everyone's app looks for it at its synced location. If you must, each person repeats **Use a shared tracker…**.

## 8. Where data is stored

| What | Location |
|---|---|
| Tracker data | `%APPDATA%\ImmigrationTracker\tracker.db` |
| Automatic backups (last 20) | `%APPDATA%\ImmigrationTracker\backups\` (**Open backups folder** in Data & Settings) |
| Reminder log / error log | `%APPDATA%\ImmigrationTracker\alerts.log`, `error.log` |

Data is per Windows user on each PC. To move to a new PC, export to Excel and import it there (or copy `tracker.db`). For a client that uses a **shared tracker** (section 7), the records live in the shared OneDrive workbook; each laptop's `tracker.db` holds a copy that updates itself.

## 9. Troubleshooting

| Problem | Fix |
|---|---|
| App doesn't start | Make sure `_internal` is in the same folder as the `.exe`; unzip again if needed. |
| "Immigration Tracker is already open" | Only one copy can run at a time, so two windows never change the same data. Use the open window (check the taskbar). |
| "Data file is in use" | Another program (a backup or sync tool, or the reminder task) had the data file open. Wait a minute and open the app again. Nothing was changed. |
| "Windows protected your PC" | **More info → Run anyway**. |
| Import says the file can't be read | Open it in Excel, **Save As → Excel Workbook (.xlsx)** without a password, and retry. |
| Import says a column is missing | Check the header row contains *EQ POSITION TITLE*, *FIRST GRANT* and *MOST RECENT FMI APPROVAL*. |
| Test email fails (Outlook) | Open Outlook once and sign in, then retry; or use SMTP. |
| No reminders arriving | Check **Data & Settings → Notifications**: the client has an active Owner, automatic sending is ticked, the background check is installed, and the "Last check" line. **Data & Settings → Reminder rules** shows which emails are On. |
| "The saved SMTP password can't be read" | The password was saved by another Windows user or on another PC. Type it again in **Notifications → Delivery** and click **Save settings**. |
| Manager / Partner never get escalations | Make sure someone on the client's team has that role and is *Active*, escalation is ticked, and the step isn't set to *Off*. Items marked *In progress* or *Done* are never escalated. |
| Escalations keep coming for an item we're handling | On **Milestones**, select the item and click **Mark in progress** (or **Mark done** when finished). |
| "Change this in the shared tracker" | The client uses a shared tracker: make the change in the Excel workbook (**Open shared tracker**). |
| Shared tracker changes don't show up | Check that OneDrive is running and synced (cloud icon in the taskbar), the folder is set to **Always keep on this device**, and the editor's Excel has **AutoSave** on. Then click **Update now**. |
| "The shared tracker can't be found" | The folder was moved or renamed, or is no longer synced. Add the shortcut again (section 7, *Join it*) and use **Use a shared tracker…**. |
| Shared tracker update "on hold" | The workbook lost more than half of the records. Restore it in OneDrive (**Version history**), or click **Apply removal** if intended. |
| Nobody gets reminders for a shared client | **Data & Settings → Import & backups → Shared tracker** shows which laptop sends them. That laptop needs automatic emails on and a complete team; or click **Send reminders from this laptop** on another one. |
| Escalations continue although we set Done in Excel | The row's dates were renewed while it already said *Done*: set it to *Not started*, then to *In progress* / *Done* again (see **Rows to check**). |
| Something went wrong message | Your data is safe. Send `%APPDATA%\ImmigrationTracker\error.log` to support. |
| Wrong old version opens | Delete any older copies of `ImmigrationTracker.exe` (e.g. on the Desktop) and use the new one. |
