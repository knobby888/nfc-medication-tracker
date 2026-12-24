# Flower Ledger — NFC Medication Tracker

A local-only Raspberry Pi flower inventory and financial ledger. Every container starts at 10g; phone scan confirmations offer estimated 0.5g or 1g deductions; the direct scan API defaults to 0.5g. Manual measurements also use half-gram increments. Stock forecasts are historical arithmetic, not medication or dosing instructions.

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

- Overview: current stock, values, compact stock rows for every non-archived container with more than 0g remaining (including unassigned NFC tags), times ordered, remaining weight and value, and separate green −0.5g and blue −1g manual deduction buttons, usage trend, delivery countdown, historical daily average and stock projections.
- Containers: empty jars only, searchable alphabetical restock links, 10g registration, half-gram or one-gram confirmed scans, measured corrections, product metadata, times ordered, and empty containers with Restock at the actual new price while keeping their NFC tags.
- Prescription cycles: automatic 28-day delivery schedule from a one-time prescription date, with delivery the following day and day 1 of each reporting cycle, countdown, dated purchases and recorded usage. Original manual cycle records are retained in a collapsed section.
- Finances: medication purchase costs separate from usage value, delivery-cycle and annual medication totals, historical expense records and known balances.
- Transactions: paginated search and filters, event types, undo, filtered detailed CSV, timestamped event snapshots.
- NFC & backups: setup instructions, CSV and SQLite backup downloads.

## CSV and backups

The database is authoritative. A local maintenance container refreshes the CSV files in `data/csv/` every minute; successful writes also refresh them immediately. CSVs are generated atomically, use UTF-8 with BOM for Excel, and escape formula-like text. Choose **NFC & backups → Backup & restore** to configure daily, weekly or monthly database backups, UK time, weekday/month day and the number of scheduled copies to retain (default 30). Monthly dates beyond the month end use its final day. The maintenance service checks every minute; if the Pi misses one or more scheduled times, it makes one catch-up backup at the next opportunity. **Backup now** saves an independent manual copy. By default, scheduled copies, manual copies and pre-restore safety copies are kept in `data/backups/`; the retention rule prunes only scheduled/legacy daily database backups. Daily CSV snapshots retain the existing 30-day policy. The main transaction ledger is never pruned.

### USB database backup destination

Existing installations remain **Internal storage** by default. To enable USB backup destinations, plug a USB flash drive or SSD into the Pi. Use an existing supported filesystem (ext4, FAT, or exFAT); the script never formats a drive. From the installation directory:

```sh
sudo bash usb-mount.sh
```

The command lists attached disks, their transport, filesystem, label, UUID and mountpoints. Identify the **USB filesystem UUID** (not the Pi's boot or data disk). Then run, replacing the example with your actual UUID:

```sh
sudo bash usb-mount.sh YOUR-UUID
```

The helper checks the USB device and mounts it under `/mnt/flower-ledger-usb/YOUR-UUID`, creates a machine-local Compose override for this dedicated directory only, and recreates the containers if the mount is not already visible. It does not expose the entire host filesystem or change the scan key. In **NFC & backups → Backup & restore**, refresh drives, select **Internal storage (SD card)**, **USB drive**, or **Internal storage + USB drive** and select the mounted USB UUID from the second dropdown. Save settings, then click **Backup now** to test. Database files appear on the drive in `FlowerLedger/`; saved backups include their source and can be downloaded or restored through the same validated preview workflow, including after a fresh install and mounting the old drive.

The USB mount helper does not edit fstab or auto-mount raw devices on a headless Pi. Run it again after a reboot or after safely reconnecting the drive unless you have already arranged a persistent host mount under the same UUID directory. To safely disconnect, wait for the backup to finish and run `sudo umount /mnt/flower-ledger-usb/YOUR-UUID` before unplugging; do not force unmount a busy drive. The app detects mounted drives, shows available space and connection state, and catches up one missed scheduled backup per destination on its next maintenance check. USB-only never falls back to internal database backups, and in Both mode the internal schedule continues independently of USB disconnects. Daily CSV snapshots, backup configuration and mandatory pre-restore safety copies stay on the Pi. A USB database backup restores the ledger, not the entire OS, Docker settings or credentials; retain your separate Pi image backups.

If a custom Compose override already exists, merge the dedicated volume from `compose.usb.yaml` yourself instead of overwriting it. The helper is deliberately opt-in so installations without USB keep the original Compose configuration.

### Restore a database

Download a current copy first. Select a saved copy or upload a compatible Flower Ledger V2 SQLite database (maximum 32 MB). Click **Preview restore** to validate its schema, integrity, records and cycle totals without changing stock. Confirm explicitly to replace the entire ledger with the selected snapshot. Changes after that snapshot are not merged, and the previous live database is automatically saved as a separate `pre-restore-*.db` copy. If the live ledger changes after preview or the preview expires, preview again. Pending phone confirmations are discarded on restore to prevent stale deductions. The separate backup schedule, Docker credentials and local address are unchanged. Restore copies validated table data atomically into the existing schema, rather than installing uploaded database schema or executable SQL. Keep separate off-device copies.

Currency output rounds to the nearest penny with half-penny ties away from zero (Excel ROUND). Costs are aggregated before rounding, so fractional-penny transaction values remain intact. The UI, receipts, CSVs and kiosk use this policy.

- transactions.csv
- inventory.csv
- purchases.csv
- prescriptions.csv
- expenses.csv
- monthly_reports.csv
- annual_reports.csv
- daily_reports.csv
- workbook_reference.csv
- lifetime_usage.csv
- lifetime_purchases.csv
- order_counts.csv
- prescription_schedule.csv

The database migration adds fields without removing prior rows, records a migration-time opening balance, and retains an additional `data/pre-analytics.db` snapshot. Historical purchase dates, previous balances, tag identities and metadata not captured by the old software are not invented; enter missing purchase dates through Containers. Legacy deductions may include manual corrections. Older costs without snapshots are estimated at current recorded price. Monthly closing inventory is partial when past balance snapshots are unknown. Report dates use Europe/London; exact event times are UTC.

## Security

The dashboard no longer requires a login. Anyone able to reach port 8088 can view, edit or download ledger data, so restrict access to your trusted LAN. Plain HTTP is not encrypted. Never port-forward or expose it to the internet. The NFC API still requires the existing `X-Scan-Key`, and dashboard forms retain CSRF protection. No `ADMIN_PASSWORD` is needed for startup; existing installations can leave the old value in `.env` for rollback. Keep `.env`, database and CSV records private, and regularly copy backups to a secure separate device. Git ignores the data directory and credentials. Only source code and synthetic tests belong in this public repository.

## Testing

```sh
python -m pip install Flask==3.1.2 gunicorn==23.0.0 tzdata openpyxl==3.1.5 defusedxml==0.7.1
python -m unittest -v test_tracker.py
```

The tests use temporary databases and synthetic products. They cover both previous schemas, password-free dashboard access, scan authentication and compatibility, duplicate concurrency, reversal, correction, reuse, report exports, and views.

## Import existing workbook and assign tags later

On the Containers page, choose **Import your Excel stock list**, upload your .xlsx workbook locally, review the list and confirm the selected rows. The importer recognises the original `info` sheet columns: Item, order QTY, Price, QTY, original cost, Tried, 2nd cost and Good. Non-flower names matching vape/oil/cartridge/accessory/placeholder patterns are excluded; check the preview for ambiguous names. Quantities round half-up to the nearest 0.5g, with 10g container capacity. Positive opening stock is valued from the sheet's price/quantity ratio when available; historical original cost is a reference for empty entries. Dates, manufacturer, batch and CBD values absent from the sheet are not invented. THC is copied only from the T-number in a product name.

Imports are idempotent by product name (case-insensitive). Existing containers retain their balance, price and assigned tag. Imported opening balances do not create fictional purchase or usage records; original sheet figures are kept as workbook references and exported in `data/csv/workbook_reference.csv`. Empty historical entries remain at zero. Use "New 10g container" to register an actual newly received purchase without changing an historical record.

Choose a saved tag or enter a new tag at registration or restock. To assign an unlinked stocked jar without creating a purchase, use **NFC & backups → NFC tag setup**. It must match your iPhone Shortcut's JSON tag value. The app rejects duplicate active tag names and does not deduct stock when you assign one. The original scan API is unchanged; the optional display mode is described below. You can also manually register a container without a tag and assign it later. The workbook is parsed on the Pi, not sent to third-party services; only selected data is saved in the local database. Never commit the workbook or exports to GitHub.

## Import historical lifetime usage

From **Overview → Lifetime ledger → Import historical usage**, upload the original Excel workbook locally (or enter its cumulative lifetime grams). The importer reads the latest month/year-to-date or lifetime summary in column D of the single matching current `Data ...` sheet; it does not add cumulative rows together. Review the amount and choose the counting policy. The default adds only app deductions recorded after confirmation, for a spreadsheet that already includes existing scans. Select all app usage only if none of those existing scans are included in the spreadsheet.

The baseline is stored to two decimal places, separately from the unchanged half-gram transaction ledger. New valid deductions advance it by their recorded weight (0.5g or 1g); reversing a counted deduction removes that exact weight. Reversing an already-excluded pre-import deduction does not change the imported baseline. An identical import with the same policy preserves the existing cutoff. A replacement supersedes the previous baseline and establishes a new cutoff according to the selected policy. Current stock, dated reports, financial totals and the NFC API are unchanged. The active lifetime figure and the audit history of replaced baselines are exported locally in `data/csv/lifetime_usage.csv` and included in database backups. No spreadsheet contents are placed in source code.


## Automatic prescription schedule

Open **Prescriptions**, enter the date of your prescription (the day before delivery), and select **Start automatic schedule**. Alternatively, after upgrading, run `docker compose exec -T tracker python app.py set-schedule YYYY-MM-DD` with your actual start date (use sudo if Docker requires it). The date is stored in the local database, not the repository.

The administrative prescription date recurs every 28 days. Expected delivery is the following day, which is day 1 of the reporting cycle. Every reporting cycle ends 27 days after delivery (inclusive). Existing saved prescription dates are reused without migration or re-entry. Dates and countdowns roll over automatically using the UK local date; no new cycles need to be entered manually. Delivery dates are estimates based on the schedule, not confirmations from a pharmacy. The page shows the current cycle, next delivery, the four upcoming cycles and collapsed previous cycles. The Overview uses the same schedule for its countdown and projections.

Usage is grouped by recorded local scan date and purchased stock/cost by dated purchases, excluding imported stock references. The historical lifetime baseline is not allocated to dated cycles, and no usage, purchase or prescription records are manufactured. Existing manually entered records and their product assignments remain in the original table and `prescriptions.csv`. If an original record exactly matches the administrative prescription dates, its recorded allowance is displayed for that cycle only. Automatic delivery periods (including upcoming dates, with no invented usage) are exported in `prescription_schedule.csv`, with prescription date, delivery date, cycle usage, purchase costs, additional expenses, total spend and known period-end inventory. Changing the start date recalculates the schedule without changing stock or transactions.


Delivery-cycle statistics replace calendar-month statistics on the Overview and Finances pages. The default usage chart runs from delivery day through today; daily usage/cost averages use elapsed delivery-cycle days and the seven-day value is capped at the current cycle start. Forecasts use the cycle-to-date rate; alternate chart windows are explicitly rolling. Finance reports group dated medication purchases by their recorded dates; legacy expense data remains in historical CSVs, and calculate average purchase spend over completed scheduled cycles only. Earlier records remain in lifetime totals, daily and calendar exports; they are not retrospectively attributed to unconfigured delivery cycles. Calendar-month and annual CSVs remain available for compatibility. The schedule uses expected dates and does not infer an actual late or early delivery.

## Live countdown and dashboard updates

The Overview and Prescriptions pages count down to UK midnight at the next scheduled delivery date, updating every second. On delivery day the current cycle has already started, so the clock counts toward the following delivery. No delivery time is assumed. The countdown uses server time and absolute timestamps, including the UK daylight-saving clock changes.

The visible Overview, Prescriptions and Finances pages check for changes every five seconds and refresh read-only regions when scans, other ledger writes or a UK date rollover occur. Open entry forms are not replaced. Updates pause in hidden tabs and resume when the page is visible; the status line indicates connection failures. This works entirely on the local network. The inventory page's per-container time ratio uses its loaded stock snapshot.

Live inventory projections use the precise fractional days until the next delivery. Cycle-to-date rates use recorded usage and elapsed cycle time in 24-hour units, with a one-day minimum denominator to avoid extreme first-day estimates. These are inventory estimates, not dosage guidance. Actual stock and recorded usage never change because time passes; only recorded transactions change balances. The dated CSV reports and lifetime history retain their original transaction-based calculations.

Test the server with `python -m unittest -v test_tracker.py` and the clock and simulated browser refresh with `node test_live.js`.


## Tried counts, restocking and lifetime purchase value

The Info sheet's **Tried** column is the opening count of times ordered for each strain. The Overview and container tiles display that opening count plus new registered 10g purchases of the same case-insensitive product name. The original workbook reference is counted once, not multiplied by the number of container rows. A previously registered container to which the workbook reference was attached is assumed included in the opening Tried count; later matching registrations increment it. Unreferenced strains count their actual registered purchases. The original workbook values remain available in `workbook_reference.csv`; the combined totals are in `order_counts.csv`.

Stocked containers only appear on Overview as compact rows. The blue −1g button records one atomic 1g inventory deduction, including its full cost, while the green −0.5g button and direct NFC scan API retain their half-gram behaviour. Phone scan confirmation pages offer both amounts. The 1g button is disabled if less than 1g remains, and the server also rejects insufficient stock. Both manual deductions share the existing five-second duplicate protection. NFC tags additionally have a ten-second cooldown per tag. In Transactions, Undo restores the exact deduction weight; the Overview Undo button still cancels a mistakenly registered container.  Tap the product name or Details to manage an individual stocked jar, including the edit and measured correction forms. Empty containers stay in the Containers page, and a successful registration or restock goes directly to the stocked card on Overview. No stock records or calculations are changed by the page separation.

When a container reaches 0g, it leaves the stocked Overview and stays in Containers as an empty tile. Choose **Restock 10g** directly on its tile. Every previously archived empty container that has not already been restocked appears in the same list, even when multiple containers share a strain name. The restock dropdown lists released tag names and tags held by empty containers, including those previously archived. Tags held by stocked jars cannot be taken. Superseded purchase rows remain in history only. There is no archive action or separate archive section. Enter the price actually paid for the new 10g quantity, the date received, and optionally the new batch and NFC tag. A currently linked empty container's tag is selected by default; after clearing assignments, choose the tag explicitly. The app retains the prior purchase in history and creates a new active purchase with the same product details and the new price, reusing the selected tag atomically. Empty containers keep their tags until restocking or until the tag is explicitly reused on a new purchase. Old purchase prices, scan snapshots and records remain unchanged. Each source container can be restocked once, preventing repeated clicks or concurrent submissions from buying the same container twice; use its replacement for the next restock, or register additional separately received containers. A stocked container's tag is never taken; reusing an empty container's tag releases its old link atomically.

The simplified Overview shows current-cycle statistics and two lifetime totals. Original finance reports are collapsed, with CSV files and transaction history retained. Purchase spend is separate from usage value and additional expenses. To initialise lifetime medication spending, choose **Overview → Lifetime totals → Manage lifetime opening totals** and upload the workbook (the importer reads the value directly beneath **Meds to Date** in column I of the Info sheet), or enter that amount manually. Preview and select the overlap policy: only newly registered purchases if the opening sum includes the current ledger, or all app purchases if none are included. The command `docker compose exec -T tracker python app.py set-purchase-baseline AMOUNT after` also saves a local opening total using the first policy. Repeating the same amount and policy preserves the original cutoff. This does not change your lifetime usage baseline, stock, or existing records.

Lifetime purchase values are stored as an opening amount plus actual new purchase prices. Imported opening stock references are not new purchases for the lifetime total or Tried count, even if a purchase date is later added for cycle reporting; restocking adds one new purchase, not the previous reference cost. The audit of starting amounts and the active lifetime value is in `lifetime_purchases.csv`. All actual historical medication figures remain local; the repository contains only source code and synthetic tests.

### Undoing an accidental container registration or restock

Choose **Undo added container** on Overview (stocked containers) or on its tile under Containers, including a container already corrected to 0g. Review and confirm the cancellation; do not use a measured stock correction to remove an incorrectly registered purchase. The cancelled container is hidden from stock, tag assignment, the product index and purchase reports. Its app-recorded purchase, order count and scan contributions are excluded from all derived statistics and CSV summaries, and its tag is released. A cancelled restock leaves its source empty container available again for a genuine replacement. The original row, transactions, and cancellation remain in the database; transaction CSV rows identify cancelled containers, show zero counted changes/costs for them, and preserve original changes and costs in separate audit columns. Independently imported lifetime opening totals (including spreadsheet historical counts) are not rewritten. Cancel only an erroneous entry, not a genuine purchase that has been consumed. 

### Resetting NFC assignments

On the existing Pi, open **NFC & backups → NFC tag setup → Clear all NFC assignments**, tick the confirmation and click Clear all assignments once. The app releases every currently linked tag, retaining the names as reusable choices and preserving stock, order counts, scans, original prices and history. This is an explicit one-time action, not a reset on every upgrade. Tag scans will not work until the tag is linked to a stocked container again. Restock, Register and NFC setup dropdowns show only available tag names, without old product labels. Tags held by stocked jars are excluded; tags held by empty jars or previously released can be assigned to any product. Existing tag associations and automatic reassignment behaviour are unchanged. To add a new numbered tag, leave the saved dropdown blank and enter the exact new name matching your phone automation.

Net stock reduction weight and value are omitted from the web interface to keep container and finance views simple; the original figures remain available in the inventory CSV and underlying ledger.

The Containers page provides a compact alphabetical product index and name search for empty jars available to restock. Duplicate strain names share one link with a count. Original spreadsheet details are retained in the database and CSV exports but are not displayed as panels. The former Product catalogue page redirects to Containers.

### Current cycle medication purchases

On Finances, click **This cycle medication purchases** to jump to the individual dated flower purchases used to calculate the cycle's purchase total. The list includes registered purchases and imported spreadsheet containers with an explicitly entered purchase date within the cycle through today. Undated opening stock, cancelled containers and future dates remain excluded. Dates entered on existing spreadsheet rows already saved before this update are honoured automatically. Their saved 10g price and purchased weight are counted in dated reports, not the remaining weight. These entries are marked as spreadsheet purchases in the breakdown and purchase CSVs. Each purchase shows its date, strain, container ID, purchased grams, and price paid. Export those same medication-only line items as `current_cycle_purchases.csv`.

Current finance tiles and charts focus on medication purchases and usage value. The additional expense entry form and duplicate combined-spending tile have been removed. Previously recorded non-medication expenses remain in historical records and the existing CSV files, including `current_cycle_spending.csv`, without changing medication purchase totals.

The Overview inventory hero includes six compact live tiles for estimated stock at next delivery, daily recorded average (grams per day using elapsed delivery-cycle time), daily recorded cost, cycle usage value, recorded today, and used this cycle. The delivery stock estimate uses the existing live projection, displays 0g for a projected shortage, and displays a dash when no projection is available. Remaining stock value is still shown on Finances. The daily average updates live using the same calculation as the detailed Overview metric. Cycle medication purchases and their breakdown remain on Finances.

### Undo and redo in Transaction history

Every ledger row now has an Undo (or Redo) control. Usage deductions restore the exact recorded weight and remove their usage value from totals. New stock corrections, container registration/restock, cancellation, archive, tag assignment/release and metadata changes retain their prior state locally so that they can be reversed. Related records from a single restock or tag move are reversed together; imported containers and a bulk tag reset can be undone individually. The confirmation prompt identifies linked operations. Undoing an undo can reapply the original change when safe.

If later related changes conflict, undo the newer operation first. The server validates again at submission, including container capacity, tag ownership and replacement chains; duplicate requests cannot reverse a transaction twice. Older records remain reversible where their previous values were stored (e.g. scans, measured corrections and many tag/archive records). Legacy opening snapshots and older edits/cancellations with missing prior details show a disabled Undo with a reason instead of inventing previous data. Cancelled or reversed records and linked reversal records remain in the ledger and CSV. The ten-second NFC cooldown remains in force after undo to prevent accidental repeat deductions.

### Confirm each phone scan

Open **NFC & backups → iPhone NFC setup** to copy the display URL. In each iPhone NFC automation, use Get Contents of URL with `http://PI-IP:8088/scan?display=1`, POST, the existing X-Scan-Key header and the JSON tag value. Immediately after that action add **Open URLs** using the Contents of URL variable. Remove any older Get Dictionary Value / Speak Text and unconditional Wait, Find Tabs, Close Tab and Go to Home Screen actions; they can dismiss the confirmation before you press the button. Run the automation immediately on an unlocked phone connected to the Pi's network.

The initial screen is blue and shows current stock, with green **Confirm −0.5g** and blue **Confirm −1g** buttons, each showing expected remaining stock and cost. Nothing is deducted until you select one amount. The 1g button is disabled when less than 1g remains, and the server checks stock again at confirmation. A 1g scan is recorded as one transaction with its full weight and cost and can be undone in one action. Cancel, close the page or let the request expire to leave the inventory unchanged. Confirm uses a signed, expiring, server-stored single-use request: concurrent taps, page reloads and old completed links never record a second deduction. A reassigned tag cannot be confirmed against a different container. The resulting green receipt shows the actual committed deduction, new remaining stock and cost. Duplicate, empty, invalid or unknown-tag scans show an amber warning. A successful scan keeps the ten-second per-tag cooldown. Receipt links expire after ten minutes and do not contain the scan key. The original non-display `POST /scan` JSON API remains direct for legacy integrations; every phone automation must use `?display=1` to require confirmation.

#### Optional automatic tab cleanup

The phone can now check the signed receipt URL by adding `/status` to it (GET only). It returns plain text `pending`, `recorded`, `cancelled`, or `rejected`. This never records a scan, extends the expiry, or changes any stock. To close the tab automatically after confirmation, keep the existing Get Contents of URL (POST) and Open URLs actions. Add a helper Shortcut which takes the original receipt URL as input: repeat 30 times, wait two seconds, GET the input URL plus `/status`, and inspect its response. If recorded, wait five seconds to display the green receipt, find Safari tabs matching the original full receipt URL (not the status URL), close the result, go to Home Screen and stop the Shortcut. If not pending and not recorded, stop without hiding the warning. Stop after the loop without closing an unconfirmed tab. This optional cleanup depends on iOS permitting Shortcuts to continue running in the background; no ordinary website can guarantee closing a Safari tab or returning to the iPhone Home Screen itself.

### Wall-mounted iPad kiosk

The full kiosk prioritises every stocked container, with no six-jar limit. The portrait layout puts names, exact remaining weights and progress bars in a compact responsive grid above the delivery countdown, daily recorded cost, daily recorded average and projected stock at next delivery. Low stock (2g or less) is highlighted; long lists remain scrollable. Empty or archived jars are not shown, and the summary-only option still omits container details.

Open **NFC & backups → iPad kiosk display**. Preview the password-free `/kiosk` page, or choose Create kiosk link and copy the URL into a supported webpage screensaver or browser on a trusted local network. Existing kiosk links use a separately generated random key, not the scan key; disabling or regenerating the link revokes that particular URL. The kiosk layout itself is read-only, but the main dashboard and the ordinary `/kiosk` URL are open to anyone who can reach the service. Never share the link outside the trusted network. Existing HTTP connections are local and not encrypted. No third-party services or assets are used. The optional summary-only URL hides product names and prices on screen; it is a display preference, not a separate permission boundary. The display automatically refreshes every five seconds, uses a UK clock and delivery countdown, and indicates lost connectivity; the hosting iPad/browser controls whether it stays awake. It doesn't control HomeKit or change iPadOS screensaver behavior.

### Correcting an incorrectly dated purchase

Use **Correct date** beside a purchase in the current cycle medication breakdown, or **Edit details** on the container to enter its actual purchase date and price. This also works for spreadsheet-imported containers. Enter its true purchase date or clear the field if the date is unknown. Dated reports immediately recalculate from the new date while the purchase amount, current stock, scan history, and lifetime totals remain unchanged. A date correction is recorded in the transaction ledger; it doesn't cancel a genuine older purchase.
