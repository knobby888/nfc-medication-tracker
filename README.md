# Flower Ledger — NFC Medication Tracker

A local-only Raspberry Pi flower inventory and financial ledger. Every container starts at 10g; scans deduct an estimated 0.5g. Manual measurements also use half-gram increments. Stock forecasts are historical arithmetic, not medication or dosing instructions.

## Upgrade an existing installation

From the existing installation directory, fetch and switch to the analytics branch. Ensure there are no uncommitted source changes first.

```sh
cd ~/nfc-medication-tracker
git fetch origin
git switch -c v2-analytics --track origin/v2-analytics
sudo bash upgrade.sh
```

The upgrade script builds the new image while the previous container runs, stops the service, copies the entire local data directory, retains the exact old Docker image, then starts and checks the new dashboard. The existing `.env`, port 8088, and iPhone Shortcuts `POST /scan` API are retained. No cloud connection or Excel integration is required.

If the branch already exists locally, use `git switch v2-analytics && git pull --ff-only` instead of the branch-creation command. For a fresh install, clone the analytics branch and run `sudo bash install.sh` (requires Docker, Compose, Git, and OpenSSL).

### Rollback

```sh
sudo bash rollback.sh
```

This restores the exact pre-upgrade Docker image and data copy. Data recorded after the upgrade is preserved separately but is not included in the restored dashboard. Do not run the upgrade repeatedly until you have confirmed the previous version works. Keep the backups off-device too.

## Pages and functionality

- Overview: current stock, values, usage trend, delivery countdown, historical daily average and stock projections.
- Containers: 10g registration, half-gram scans, measured corrections, product metadata, archived containers and reusable tags.
- Prescription cycles: non-overlapping user-entered dates (defaults 28 days), optional prescribed allowance, attached purchases, expenditure and recorded usage.
- Finances: purchase costs separate from usage value, device/consultation expenses, monthly and annual totals, known historical balances, reconciliation.
- Catalogue: grouped purchase count, ratings, price-per-gram range and repeat purchases.
- Transactions: paginated search and filters, event types, undo, filtered detailed CSV, timestamped event snapshots.
- NFC & backups: setup instructions, authenticated CSV and SQLite backup downloads.

## CSV and backups

The database is authoritative. A local maintenance container refreshes the eight CSV files in `data/csv/` every minute; successful writes also refresh them immediately. CSVs are generated atomically, use UTF-8 with BOM for Excel, and escape formula-like text. Daily database snapshots and daily CSV sets are kept under `data/backups/` for up to 30 days. The main transaction ledger is not pruned.

- transactions.csv
- inventory.csv
- purchases.csv
- prescriptions.csv
- expenses.csv
- monthly_reports.csv
- annual_reports.csv
- daily_reports.csv

The database migration adds fields without removing prior rows, records a migration-time opening balance, and retains an additional `data/pre-analytics.db` snapshot. Historical purchase dates, previous balances, tag identities and metadata not captured by the old software are not invented; enter missing purchase dates through Containers. Legacy deductions may include manual corrections. Older costs without snapshots are estimated at current recorded price. Monthly closing inventory is partial when past balance snapshots are unknown. Report dates use Europe/London; exact event times are UTC.

## Security

Local trusted LAN only. Plain HTTP is not encrypted. Never port-forward or expose it to the internet. Keep `.env`, database and CSV records private, and regularly copy backups to a secure separate device. Git ignores the data directory and credentials. Only source code and synthetic tests belong in this public repository.

## Testing

```sh
python -m pip install Flask==3.1.2 gunicorn==23.0.0 tzdata
python -m unittest -v test_tracker.py
```

The tests use temporary databases and synthetic products. They cover both previous schemas, scan authentication and compatibility, duplicate concurrency, reversal, correction, reuse, report exports, and views.
