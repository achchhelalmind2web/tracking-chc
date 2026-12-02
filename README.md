# tracking-chc

Classifies every tracking number in `order_awb_number` and saves the result in `order_awb_clearance` (one row per `order_awb_number` row). Rules, in this order:

| Tracking number | Classification | Lookup |
|---|---|---|
| Shipping country (order's latest address) not in the EU list | `Not applicable` | none |
| `TY…` (TOPYOU) or `SFC…` (SFC) | `CHC` | none |
| Any other carrier (not `YT…`) | `Non-CHC` | none |
| `YT…` (YunExpress), `productCode` ends in `-CHC` | `CHC` | yuntrack.com |
| `YT…`, any other `productCode` | `Standard` | yuntrack.com |
| `YT…`, yuntrack answered without a `productCode` | `Not checked` (never Standard) | `failed`: retried until `MAX_RETRIES`, and past it while the AWB is younger than `FAILED_RETRY_DAYS` |
| `YT…`, no answer, HTTP error or dead browser | `Not checked` (never Standard) | `unreachable`: retried on every later run, never uses up a retry |

YunExpress numbers are looked up once, `BATCH_SIZE` (max 100, yuntrack's own ceiling) numbers per request, at most `MAX_REQUESTS` requests per run with `REQUEST_DELAY_SECONDS` between them. Numbers that are already classified are skipped.

A failed lookup is retried, but how far depends on what failed. `unreachable` means the request itself never produced an answer, which says nothing about the number, so every later run tries it again and no retry is consumed. `failed` means yuntrack answered and had no `productCode` for it; that counts towards `MAX_RETRIES`, except that a parcel yuntrack has not registered yet looks exactly the same, so a `failed` number whose AWB is younger than `FAILED_RETRY_DAYS` keeps being retried past the ceiling, once every `FAILED_RETRY_HOURS`. `needs_attention = 1` and an `ERROR` line in the log are set only once the number is actually given up on, so the flag means "look at this", not "still working on it".

A found YunExpress number whose `productCode` and `actualClearanceService` disagree is also flagged with `needs_attention = 1` and an `ERROR` line in `tracking_chc.log` with the reason (`lookup_error` stays empty; it only holds failed-lookup reasons). Examples: `-CHC` with a clearance service not in `CHC_CLEARANCE_SERVICES` (default `SP2211`), or a non-CHC code with one that is in it. The classification still follows `productCode`. An empty clearance service is not flagged, because yuntrack often leaves it out.

TOPYOU's tracking site (track.szty56.com) shows no service code, so `TY` = CHC is a rule, not a check. SFC's site (sfcservice.com) does show a service code (`ship_type_code`, e.g. `STEXPTHPH`); the script does not read it yet.

## Server setup from scratch (Ubuntu 20.04)

Run everything as a normal user with `sudo`, not as root. The guide installs to `/var/www/html/tracking-chc`; change the path everywhere if you use another one.

### 1. System packages

```bash
sudo apt update
sudo apt install -y curl ca-certificates rsync mysql-client
```

### 2. Python 3.12

Ubuntu 20.04 ships Python 3.8, and Playwright 1.64 needs 3.10+ (`pyee` needs 3.12). Install 3.12 with `uv`, which downloads a standalone Python and leaves the system Python untouched:

```bash
curl -LsSf https://astral.sh/uv/install.sh | sh
source ~/.local/bin/env          # or open a new shell
uv python install 3.12
```

### 3. Copy the code to the server

From your local machine (the code is not in git):

```bash
rsync -av --exclude venv --exclude .env --exclude '*.log' --exclude __pycache__ \
  /var/www/html/tracking-chc/ USER@SERVER:/var/www/html/tracking-chc/
```

On the server you should now have `main.py`, `requirements.txt`, `.env.example`, `create_table.sql`, `alter_table.sql`, `alter_country_indexes.sql` and this README.

### 4. Virtual environment and packages

```bash
cd /var/www/html/tracking-chc
uv venv --python 3.12 venv
uv pip install --python venv/bin/python -r requirements.txt
venv/bin/python --version        # Python 3.12.x
```

### 5. Chromium for Playwright

```bash
cd /var/www/html/tracking-chc
sudo venv/bin/playwright install-deps chromium
venv/bin/playwright install chromium
```

Playwright no longer officially lists Ubuntu 20.04. If `install-deps` fails on package names, install the Chromium libraries directly and carry on:

```bash
sudo apt install -y libnss3 libnspr4 libatk1.0-0 libatk-bridge2.0-0 libcups2 libdrm2 \
  libxkbcommon0 libxcomposite1 libxdamage1 libxfixes3 libxrandr2 libgbm1 libpango-1.0-0 \
  libcairo2 libasound2 libatspi2.0-0 libxshmfence1 fonts-liberation
```

Check that Chromium starts:

```bash
venv/bin/python -c "
import asyncio
from playwright.async_api import async_playwright
async def t():
    async with async_playwright() as p:
        b = await p.chromium.launch(headless=True); print('chromium ok', b.version); await b.close()
asyncio.run(t())"
```

If it fails with `error while loading shared libraries: libXXX.so`, install the package that provides that file (`apt-file search libXXX.so`) and try again.

### 6. Database table

First check whether the table already exists, and whether it has the latest columns:

```bash
mysql -h DB_HOST -u ADMIN_USER -p dropshipping_db -e "SHOW COLUMNS FROM order_awb_clearance LIKE 'needs_attention';"
```

| Result | Meaning | Run |
|---|---|---|
| `Table … doesn't exist` | New server | **6a** |
| Empty (no row) | Table from before the requirement update | **6b** |
| One row (`needs_attention`) | Columns up to date | **6c** check only |

**6a. New server: create the table**

```bash
mysql -h DB_HOST -u ADMIN_USER -p dropshipping_db < create_table.sql
```

`create_table.sql` is the same statement as the `order_awb_clearance` block at the end of the dropshipping repo's `migration.sql`, and already has every column. Do not run `alter_table.sql` after it.

**6b. Existing table: add the new columns**

`alter_table.sql` adds `actual_clearance_service`, `lookup_status`, `lookup_attempts`, `lookup_error`, `needs_attention`, the `idx_needs_attention` index, and the new `classification` comment. Existing rows keep their data and get empty or 0 values in the new columns.

```bash
mysqldump -h DB_HOST -u ADMIN_USER -p dropshipping_db order_awb_clearance > order_awb_clearance_backup.sql
mysql -h DB_HOST -u ADMIN_USER -p dropshipping_db < alter_table.sql
mysql -h DB_HOST -u ADMIN_USER -p dropshipping_db -e "SHOW COLUMNS FROM order_awb_clearance;"
```

The last command should list `actual_clearance_service` after `product_code`, and `lookup_status`, `lookup_attempts`, `lookup_error` and `needs_attention` after `classification`. Run `alter_table.sql` only once: a second run stops with `Duplicate column name`, which is harmless and means it is already applied.

Rows saved before the update were classified under the old rules: no country rule, no `Non-CHC`, no lookup status. They are not re-checked automatically. To classify everything again under the current rules, empty the table and run the script (step 10):

```sql
TRUNCATE order_awb_clearance;
```

**6c. Existing table: add the country indexes**

Skip this on a new server (6a already has them). Otherwise, after 6b if you needed it, check whether the indexes exist:

```bash
mysql -h DB_HOST -u ADMIN_USER -p dropshipping_db -e "SHOW INDEX FROM order_awb_clearance WHERE Key_name IN ('idx_country_id', 'idx_country_code');"
```

No rows means they are missing:

```bash
mysql -h DB_HOST -u ADMIN_USER -p dropshipping_db < alter_country_indexes.sql
```

It adds `idx_country_id` and `idx_country_code`. The script itself never filters by country; the indexes are for reports and SP queries such as "all CHC parcels to NL". Run it only once: a second run stops with `Duplicate key name`, which is harmless.

Every `ADMIN_USER` step needs a login with `CREATE`/`ALTER` rights; the script's own user from step 7 does not have them.

### 7. Database user (recommended)

Give the script its own user with only what it needs, instead of the app's main login:

```sql
CREATE USER 'tracking_chc'@'%' IDENTIFIED BY 'a-strong-password';
GRANT SELECT ON dropshipping_db.order_awb_number TO 'tracking_chc'@'%';
GRANT SELECT ON dropshipping_db.orders_shipping_address TO 'tracking_chc'@'%';
GRANT SELECT ON dropshipping_db.country TO 'tracking_chc'@'%';
GRANT SELECT, INSERT, UPDATE ON dropshipping_db.order_awb_clearance TO 'tracking_chc'@'%';
GRANT SELECT, INSERT, UPDATE ON logs_db.crons TO 'tracking_chc'@'%';
```

Replace `'%'` with the server's IP or `'localhost'` if MySQL runs on the same machine.

### 8. Configuration

```bash
cd /var/www/html/tracking-chc
cp .env.example .env
chmod 600 .env
nano .env
```

| Key | Meaning |
|---|---|
| `DB_HOST`, `DB_PORT`, `DB_NAME`, `DB_USER`, `DB_PASSWORD` | Database login from step 7 |
| `LOG_DB_NAME` (default `logs_db`), `LOG_DB_HOST`, `LOG_DB_PORT`, `LOG_DB_USER`, `LOG_DB_PASSWORD` | Where the `crons` run log lives. Empty values reuse the `DB_*` login; set them if the log DB is on another server |
| `DRY_RUN` | `true` only logs what would be saved; `false` writes. Keep `true` for the first run |
| `BATCH_SIZE` | YunExpress numbers per request, max 100 (yuntrack returns only 100 whatever you ask for) |
| `MAX_REQUESTS` | YunExpress requests per run (so up to `BATCH_SIZE × MAX_REQUESTS` numbers) |
| `MAX_RETRIES` | `failed` lookups before a number is given up on and flagged `needs_attention = 1`. `unreachable` lookups never count towards it |
| `FAILED_RETRY_DAYS` | Keep retrying a `failed` number past `MAX_RETRIES` while its AWB is younger than this (default 14), because a parcel yuntrack has not registered yet answers the same way |
| `FAILED_RETRY_HOURS` | Least time between those extra retries (default 12), so a young number costs one attempt a day rather than one per run |
| `CHC_CLEARANCE_SERVICES` | Comma-separated `actualClearanceService` codes that mean CHC (default `SP2211`); used only for the mismatch flag |
| `REQUEST_DELAY_SECONDS` | Pause between requests. Lower is faster but risks YunExpress blocking the server |
| `RESPONSE_WAIT_SECONDS` | Longest wait for YunExpress to answer one number |
| `FROM_DATE` | `YYYY-MM-DD`: only numbers whose `order_awb_number.created_at` is on or after this date. Empty = all |

### 9. First run (dry run)

```bash
cd /var/www/html/tracking-chc
venv/bin/python main.py
```

Check the output:

- `FROM_DATE=…, N numbers to process`: the database login and date filter work.
- `Looking up 50 YunExpress numbers` then `YT… => THPHR SP0243 PT (Standard)`: the YunExpress lookup works.
- `[DRY RUN] ids=…`: what would be saved.
- `Run summary: {...}` at the end.

### 10. Real run

Set `DRY_RUN=false` in `.env`, then:

```bash
cd /var/www/html/tracking-chc
venv/bin/python main.py
```

Always run it from this folder: the log file `tracking_chc.log` is written to the current directory.

Every real run is recorded in `logs_db.crons` with `cron_type = 227` (`start_time`, `end_time`), the same way as the PHP crons. If a run started less than an hour ago has no `end_time` yet, a new run logs `still running; skipping` and exits, so overlapping cron runs cannot happen. An open run older than an hour counts as stuck: it is closed (`status = 0`) and the new run continues. Dry runs do not touch `crons`.

```sql
SELECT id, start_time, end_time, status FROM logs_db.crons WHERE cron_type = 227 ORDER BY id DESC LIMIT 10;
```

One run looks up at most `BATCH_SIZE × MAX_REQUESTS` YunExpress numbers (250 by default); the summary's `waiting` count is what is left for the next run. Run it again to continue:

```bash
cd /var/www/html/tracking-chc
for i in 1 2 3 4 5; do venv/bin/python main.py; done
```

For a long session over SSH, start it inside `screen` (`sudo apt install -y screen`, then `screen -S chc`) so a dropped connection does not stop it.

### 11. Cron (twice a day)

Do this only after step 10 has run cleanly by hand.

1. Use the **same Linux user** that ran `playwright install chromium` in step 5. Chromium is stored in that user's home folder (`~/.cache/ms-playwright`), so a cron job under another user, such as root, cannot find it.

2. Check the server's time zone, because cron times use it:

   ```bash
   timedatectl | grep "Time zone"
   ```

3. Make sure `.env` has `DRY_RUN=false`, and that the `logs_db.crons` grant from step 7 is in place. Without that grant every cron run stops with `Access denied`.

4. Open the crontab:

   ```bash
   crontab -e
   ```

5. Add this line. It runs at 06:00 and 18:00 server time:

   ```
   0 6,18 * * * cd /var/www/html/tracking-chc && venv/bin/python main.py >> cron.log 2>&1
   ```

   | Part | Why |
   |---|---|
   | `0 6,18 * * *` | Minute 0 of hours 6 and 18, every day. Change the hours as needed, e.g. `0 9,21 * * *` |
   | `cd /var/www/html/tracking-chc` | The script reads `.env` and writes `tracking_chc.log` in the folder it runs from |
   | `venv/bin/python` | The project's Python 3.12, not the system's 3.8 |
   | `>> cron.log 2>&1` | Keeps anything printed outside the normal log, such as a crash or Chromium failing to start |

   No `flock` is needed: the script itself skips a run while the previous one is still open in `logs_db.crons` (see step 10).

6. Save, then confirm the line is there:

   ```bash
   crontab -l
   ```

7. Test it without waiting. Temporarily set the time two minutes ahead (e.g. `42 14 * * *` at 14:40), wait, then check:

   ```bash
   tail -5 /var/www/html/tracking-chc/tracking_chc.log
   tail -5 /var/www/html/tracking-chc/cron.log
   mysql -h DB_HOST -u tracking_chc -p -e "SELECT id, start_time, end_time FROM logs_db.crons WHERE cron_type = 227 ORDER BY id DESC LIMIT 3;"
   ```

   You should see `Run summary` in `tracking_chc.log` and a new `crons` row with both `start_time` and `end_time`. `cron.log` should be empty or show the same lines; any Python error there means the run failed. Then set the time back to `0 6,18 * * *`.

**Keeping up.** One run looks up at most `BATCH_SIZE × MAX_REQUESTS` YunExpress numbers (250 by default). If the `waiting` count in the run summary keeps growing from one run to the next, more YT numbers arrive in 12 hours than one run can handle: raise `MAX_REQUESTS` in `.env`. Leave `FROM_DATE` fixed; runs only pick up numbers that are not classified yet, so it never needs to move.

**Stopping it.** Run `crontab -e` and put `#` at the start of the line, or delete the line.

## Checking the results

```sql
SELECT classification, lookup_status, COUNT(*) FROM order_awb_clearance WHERE is_deleted = 0 GROUP BY 1, 2;

SELECT c.number, c.product_code, c.actual_clearance_service, c.country_code, c.classification, m.product_id
FROM order_awb_clearance c
JOIN order_detail_mapping m ON m.id = c.order_detail_mapping_id
WHERE c.is_deleted = 0
ORDER BY c.id DESC LIMIT 20;
```

Numbers that need someone to look at them (YunExpress failed `MAX_RETRIES` times, or productCode and clearance service disagree):

```sql
SELECT number, lookup_attempts, lookup_error, updated_at
FROM order_awb_clearance WHERE needs_attention = 1 AND is_deleted = 0
GROUP BY number, lookup_attempts, lookup_error, updated_at;
```

To look a number up again, delete its rows: `DELETE FROM order_awb_clearance WHERE number = 'YT…';`

## Troubleshooting

| Symptom | Cause / fix |
|---|---|
| Every lookup fails with `No productCode for this number` or `No answer from yuntrack.com` | Open `https://www.yuntrack.com/parcelTracking?id=<number>` in a browser. If it shows nothing there either, the number is not a real YunExpress number. If it does, YunExpress may be blocking the server's IP: raise `REQUEST_DELAY_SECONDS` |
| `0 numbers to process` | Everything since `FROM_DATE` is already saved, or `FROM_DATE` is too recent |
| `Access denied` / `Unknown database` | Check the DB values in `.env` and the grants in step 7 (including `logs_db.crons`) |
| Run exits at once with `still running; skipping` | A run started under an hour ago has no `end_time`. If no run is actually going, it was killed hard: wait for the hour to pass, or close it with `UPDATE logs_db.crons SET status = 0 WHERE cron_type = 227 AND end_time IS NULL;` |
| `ValueError: time data … does not match format` | `FROM_DATE` must be `YYYY-MM-DD` |
| `Unknown column 'lookup_status'` (or `needs_attention`, `actual_clearance_service`) | The table is from before the requirement update: run step 6b |
| Chromium does not start | See step 5 |
| Cron never runs: no new `crons` row, nothing in `tracking_chc.log` | Check `crontab -l` as the right user (step 11.1), and `grep CRON /var/log/syslog` for the run. A `cd` or path typo shows up in `cron.log` |
| Cron runs but Chromium fails with `Executable doesn't exist` | The cron job belongs to a different user than the one who ran `playwright install chromium`; see step 11.1 |

Do not block Google URLs in the script to speed it up: yuntrack.com needs them, and without them it never returns tracking data.
