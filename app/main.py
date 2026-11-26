"""Entry point for the Immigration Tracker desktop app."""
from __future__ import annotations

import logging
import sys
from pathlib import Path

from PySide6.QtCore import QLockFile, Qt
from PySide6.QtGui import QFont
from PySide6.QtWidgets import QApplication, QMessageBox

from immigration_tracker import __version__
from immigration_tracker.db import Database, DatabaseBusy, default_db_path
from immigration_tracker.excel_io import import_workbook
from immigration_tracker.services import TrackerService
from immigration_tracker.ui.main_window import MainWindow
from immigration_tracker.ui.theme import FONT_FAMILIES

WORKBOOK_NAME = "Expatriate Quota & CERPAC Tracker.xlsx"
log = logging.getLogger("immigration_tracker")


def _seed_if_empty(db: Database) -> None:
    """First run: load the Excel tracker sitting next to the app, if present."""
    if db.has_records():
        return
    base = Path(sys.executable).parent if getattr(sys, "frozen", False) else Path(__file__).resolve().parent.parent
    bundled = Path(getattr(sys, "_MEIPASS", base))
    candidates = [base / WORKBOOK_NAME, bundled / WORKBOOK_NAME, Path.cwd() / WORKBOOK_NAME,
                  *sorted(base.glob("*Expatriate Quota*CERPAC Tracker*.xlsx"))]
    for candidate in candidates:
        if candidate.exists():
            try:
                rep = import_workbook(str(candidate))
                db.replace_all(rep.positions, cerpacs=rep.cerpacs, permits=rep.permits)
            except Exception:  # first-run convenience only; the user can still import manually
                log.exception("Auto-import of %s failed", candidate)
            return


def _install_error_handler() -> None:
    """Log unexpected errors and show a friendly message instead of silently failing."""
    log_file = default_db_path().with_name("error.log")
    logging.basicConfig(filename=str(log_file), level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    def handler(exc_type, exc, tb):
        log.error("Unhandled error", exc_info=(exc_type, exc, tb))
        if QApplication.instance() is not None:
            QApplication.restoreOverrideCursor()
            QMessageBox.critical(None, "Something went wrong",
                                 "The last action could not be completed, but your saved data is safe.\n\n"
                                 f"Details: {exc}\n\nIf this keeps happening, send this log file to support:\n"
                                 f"{log_file}")

    sys.excepthook = handler


def run_headless_alerts() -> int:
    """Invoked by the Windows scheduled task: send due reminders without opening the UI."""
    from immigration_tracker.notifications import run_alerts, setup_file_logging
    setup_file_logging()
    try:
        db = Database()
    except DatabaseBusy as exc:  # the app (or a backup tool) has the file locked: try again on the next run
        logging.getLogger("immigration_tracker.alerts").warning("Data file busy, alerts skipped: %s", exc)
        return 1
    try:
        from immigration_tracker.shared import sync_all
        sync_all(db)  # shared trackers: send from the latest version of the workbook
        return 1 if run_alerts(db, TrackerService(db)).error else 0
    except Exception:
        logging.getLogger("immigration_tracker.alerts").exception("Alert run failed")
        return 1
    finally:
        db.close()


def _single_instance() -> QLockFile | None:
    """Only one window per Windows user, so two copies never edit the same data at once."""
    lock = QLockFile(str(default_db_path().with_name("app.lock")))
    lock.setStaleLockTime(0)  # a lock left by a crashed copy is detected through its process id
    return lock if lock.tryLock(100) else None


def main() -> int:
    if "--send-alerts" in sys.argv:
        return run_headless_alerts()
    QApplication.setHighDpiScaleFactorRoundingPolicy(Qt.HighDpiScaleFactorRoundingPolicy.PassThrough)
    app = QApplication(sys.argv)
    app.setApplicationName("Immigration Tracker")
    app.setApplicationVersion(__version__)
    app.setStyle("Fusion")
    font = QFont()
    font.setFamilies(FONT_FAMILIES)
    font.setPointSizeF(9.75)
    app.setFont(font)
    _install_error_handler()

    lock = _single_instance()
    if lock is None:
        QMessageBox.information(None, "Immigration Tracker is already open",
                                "Immigration Tracker is already running. Use the open window (check the taskbar).")
        return 0

    try:
        db = Database()
    except DatabaseBusy as exc:
        QMessageBox.critical(None, "Data file is in use",
                             "Immigration Tracker can't open its data file because another program is using it "
                             "(for example a backup or sync tool, or the reminder task). Wait a minute and open the "
                             f"app again. Nothing has been changed.\n\nDetails: {exc}")
        return 1
    if db.recovered_from:
        QMessageBox.warning(None, "Data file was damaged",
                            "The tracker's data file could not be opened, so a fresh one was created. Use "
                            "Data & Settings → Import & backups → Restore previous data, or re-import your Excel "
                            f"tracker.\n\nThe damaged file was kept at:\n{db.recovered_from}")
    _seed_if_empty(db)
    try:
        db.backup_if_due()
    except Exception:  # a failed backup must not stop the app from opening
        log.exception("Daily backup failed")
    window = MainWindow(TrackerService(db))
    window.show()
    code = app.exec()
    db.close()
    lock.unlock()
    return code


if __name__ == "__main__":
    sys.exit(main())
