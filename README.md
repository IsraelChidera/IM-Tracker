# Immigration Tracker

Windows desktop app that tracks EQ positions, CERPACs, TWPs and business visas.

## Set up on a new laptop

1. Install Python 3.13 (64-bit) and Git.
2. `git clone https://github.com/IsraelChidera/IM-Tracker.git`
3. Run `setup.bat` once (creates `app\.venv`, downloads the packages).
4. Run `run_app.bat` to start the app, or `build_app.bat` to build `ImmigrationTracker.exe`.

Client data is not in Git. It lives in `%APPDATA%\ImmigrationTracker\tracker.db`. To move it, close the app on both
laptops and copy that file across, or import the Excel tracker.
The Outlook/SMTP password must be entered again on the new laptop.

Tests: `cd app`, then `.venv\Scripts\python -m pytest -q` (workbook tests are skipped without the client workbook).
