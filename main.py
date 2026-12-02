import asyncio
import json
import os
import sys
import logging
from datetime import datetime, timedelta
from urllib.parse import urlencode

import pymysql
from dotenv import load_dotenv
from playwright.async_api import async_playwright

# One env file per server, named as the first argument; a typo must not fall back to another server's settings.
ENV_FILE = sys.argv[1] if len(sys.argv) > 1 else ".env"
if not os.path.isfile(ENV_FILE):
    raise SystemExit(f"Env file not found: {ENV_FILE}")
load_dotenv(ENV_FILE, override=True)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    handlers=[
        logging.StreamHandler(),
        logging.FileHandler(os.getenv("LOG_FILE", "tracking_chc.log")),
    ],
)
log = logging.getLogger(__name__)

EU = {
    "AT", "BE", "BG", "HR", "CY", "CZ", "DK", "EE",
    "FI", "FR", "DE", "GR", "HU", "IE", "IT", "LV",
    "LT", "LU", "MT", "NL", "PL", "PT", "RO", "SK",
    "SI", "ES", "SE",
}

DRY_RUN = os.getenv("DRY_RUN", "true").lower() == "true"
BATCH_SIZE = min(100, max(1, int(os.getenv("BATCH_SIZE", "100"))))
MAX_REQUESTS = max(1, int(os.getenv("MAX_REQUESTS", "5")))
DELAY = float(os.getenv("REQUEST_DELAY_SECONDS", "1.5"))
WAIT = int(os.getenv("RESPONSE_WAIT_SECONDS", "15"))
MAX_RETRIES = int(os.getenv("MAX_RETRIES", "3"))
RESTART_EVERY = int(os.getenv("BROWSER_RESTART_EVERY", "25"))
MAX_FAILED_REQUESTS = int(os.getenv("MAX_FAILED_REQUESTS", "3"))
CHC_CLEARANCE = {c.strip().upper() for c in os.getenv("CHC_CLEARANCE_SERVICES", "SP2211").split(",") if c.strip()}

FROM_DATE = os.getenv("FROM_DATE", "").strip()
if FROM_DATE:
    datetime.strptime(FROM_DATE, "%Y-%m-%d")
BLOCKED_TYPES = {"image", "font", "stylesheet", "media"}

TABLE = "order_awb_clearance"
CRON_TYPE = int(os.getenv("CRON_TYPE", "222"))
CRON_NAME = "tracking-chc CHC classification"
COLUMNS = {
    "product_code", "actual_clearance_service", "country_code", "classification",
    "lookup_status", "lookup_attempts", "lookup_error", "needs_attention",
}


def db_connect():
    return pymysql.connect(
        host=os.getenv("DB_HOST", "127.0.0.1"),
        port=int(os.getenv("DB_PORT", "3306")),
        user=os.getenv("DB_USER"),
        password=os.getenv("DB_PASSWORD"),
        database=os.getenv("DB_NAME"),
        charset="utf8mb4",
        cursorclass=pymysql.cursors.DictCursor,
        autocommit=False,
    )


def log_db_connect():
    # logs_db.crons, same login as the app DB unless LOG_DB_* says otherwise.
    return pymysql.connect(
        host=os.getenv("DB_HOST", "127.0.0.1"),
        port=int(os.getenv("DB_PORT", "3306")),
        user=os.getenv("DB_USER"),
        password=os.getenv("DB_PASSWORD"),
        database=os.getenv("LOG_DB_NAME", "logs_db"),
        charset="utf8mb4",
        cursorclass=pymysql.cursors.DictCursor,
        autocommit=True,
    )


def start_cron():
    # Same guard as the PHP crons: skip while a run started under an hour ago is open; older counts as stuck.
    log_conn = log_db_connect()

    with log_conn.cursor() as cursor:
        cursor.execute(
            "SELECT `id`, `start_time` FROM `crons` WHERE `status` = 1 AND `end_time` IS NULL AND `cron_type` = %s",
            [CRON_TYPE],
        )
        running = cursor.fetchall()

        if running:
            started = running[0]["start_time"]
            if not started or started >= datetime.now() - timedelta(hours=1):
                log.info("Previous run (crons id %s, started %s) is still running; skipping.", running[0]["id"], started)
                log_conn.close()
                return None

            cursor.execute("UPDATE `crons` SET `status` = 0 WHERE `status` = 1 AND `cron_type` = %s", [CRON_TYPE])
            log.warning("Closed %s stuck run(s); the open one started at %s", len(running), started)

        cursor.execute(
            "INSERT INTO `crons` (`cron_type`, `cron_name`, `start_time`, `status`) VALUES (%s, %s, %s, 1)",
            [CRON_TYPE, CRON_NAME, datetime.now().strftime("%Y-%m-%d %H:%M:%S")],
        )
        crons_id = cursor.lastrowid

    return log_conn, crons_id


def end_cron(cron):
    log_conn, crons_id = cron
    try:
        with log_conn.cursor() as cursor:
            cursor.execute(
                "UPDATE `crons` SET `end_time` = %s WHERE `id` = %s",
                [datetime.now().strftime("%Y-%m-%d %H:%M:%S"), crons_id],
            )
    finally:
        log_conn.close()


def find_field(data, field):
    if isinstance(data, dict):
        # Prefer exact fields at the current level.
        for key, value in data.items():
            if key.lower() == field.lower() and value not in (None, ""):
                return value

        for value in data.values():
            result = find_field(value, field)
            if result not in (None, ""):
                return result

    elif isinstance(data, list):
        for item in data:
            result = find_field(item, field)
            if result not in (None, ""):
                return result

    return None


def clean(value, upper=False):
    if not value:
        return None
    value = str(value).strip()
    return value.upper() if upper else value


def parse_yuntrack(item):
    dto = find_field(item, "originTrackDataDTO")
    source = dto if isinstance(dto, (dict, list)) else item

    return {
        "product_code": clean(find_field(source, "productCode")),
        "clearance": clean(find_field(source, "actualClearanceService")),
        "country_code": clean(find_field(source, "destinationCountryCode"), upper=True),
    }


async def restart_browser(playwright, browser):
    # Closing a dead browser raises; only the replacement matters.
    try:
        await browser.close()
    except Exception:
        pass
    return await playwright.chromium.launch(headless=True)


async def lookup_yuntrack(browser, numbers):
    # One page load answers up to 100 comma-separated numbers; returns {number: parsed result}.
    page = await browser.new_page()
    answers = []
    statuses = []
    tasks = set()
    found = asyncio.Event()

    # The tracking data is one XHR; images, fonts and CSS only slow the page down.
    async def block(route):
        if route.request.resource_type in BLOCKED_TYPES:
            await route.abort()
        else:
            await route.continue_()

    await page.route("**/*", block)

    async def inspect(response):
        if "/Track/Query" not in response.url:
            return

        statuses.append(response.status)

        try:
            if 200 <= response.status < 300:
                answers.append(await response.json())
        except Exception:
            pass
        finally:
            found.set()

    def on_response(response):
        task = asyncio.create_task(inspect(response))
        tasks.add(task)
        task.add_done_callback(tasks.discard)

    page.on("response", on_response)

    try:
        url = (
            "https://www.yuntrack.com/parcelTracking?"
            + urlencode({"id": ",".join(numbers)})
        )

        await page.goto(
            url,
            wait_until="domcontentloaded",
            timeout=60000,
        )

        try:
            await asyncio.wait_for(found.wait(), WAIT)
        except asyncio.TimeoutError:
            pass

        if tasks:
            await asyncio.gather(*list(tasks), return_exceptions=True)

    finally:
        await page.close()

    if not answers:
        # A refused or unreadable answer is worth telling apart from no answer at all.
        if statuses:
            raise RuntimeError(f"yuntrack.com answered HTTP {statuses[-1]} with no usable data")
        raise RuntimeError(f"No answer from yuntrack.com within {WAIT}s (blocked, slow or page changed)")

    results = {}
    for answer in answers:
        for item in find_field(answer, "ResultList") or []:
            number = clean(item.get("Id"), upper=True)
            parsed = parse_yuntrack(item)
            if number and parsed["product_code"]:
                results[number] = parsed

    return results


def save_records(conn, awb_rows, number, values):
    if DRY_RUN:
        log.info("[DRY RUN] ids=%s number=%s %s",
                 [r["awb_id"] for r in awb_rows], number, values)
        return

    unknown = set(values) - COLUMNS
    if unknown:
        raise ValueError(f"Unknown columns: {unknown}")

    # One row per order_awb_number row; several rows can share a number.
    columns = ["country_id", "order_detail_mapping_id", "is_deleted", "order_awb_number_id", "number"] + list(values)
    updates = [c for c in columns if c != "order_awb_number_id"]
    sql = (
        f"INSERT INTO `{TABLE}` ({', '.join(f'`{c}`' for c in columns)}) "
        f"VALUES ({', '.join(['%s'] * len(columns))}) "
        "ON DUPLICATE KEY UPDATE "
        + ", ".join(f"`{c}`=VALUES(`{c}`)" for c in updates)
    )

    with conn.cursor() as cursor:
        cursor.executemany(sql, [
            [r["country_id"], r["order_detail_mapping_id"], r["is_deleted"], r["awb_id"], number]
            + list(values.values())
            for r in awb_rows
        ])

    conn.commit()


def sync_deleted(conn):
    # Carry later soft deletes (or restores) of AWB rows over to their clearance rows.
    sql = f"""
        UPDATE `{TABLE}` c
        JOIN `order_awb_number` a
            ON a.`id` = c.`order_awb_number_id` AND a.`is_deleted` <> c.`is_deleted`
        SET c.`is_deleted` = a.`is_deleted`
    """

    if DRY_RUN:
        log.info("[DRY RUN] is_deleted sync skipped")
        return

    with conn.cursor() as cursor:
        changed = cursor.execute(sql)

    conn.commit()
    log.info("is_deleted synced on %s rows", changed)


def load_records(conn):
    # AWB rows never classified, still unreachable, or whose lookup failed and has retries left; newest first.
    sql = f"""
        SELECT
            a.`id` AS awb_id,
            a.`number`,
            a.`order_detail_mapping_id`,
            a.`is_deleted`,
            COALESCE(NULLIF(s.`country_id`, 0), cn.`id`) AS country_id,
            COALESCE(NULLIF(s.`country_code`, ''), cs.`country_short_name`) AS ship_country,
            COALESCE(c.`lookup_attempts`, 0) AS attempts
        FROM `order_awb_number` a
        LEFT JOIN `orders_shipping_address` s
            ON s.`id` = (
                SELECT MAX(s2.`id`) FROM `orders_shipping_address` s2
                WHERE s2.`orders_id` = a.`orders_id`
            )
        LEFT JOIN `country` cn
            ON cn.`country_short_name` = s.`country_code` AND (s.`country_id` IS NULL OR s.`country_id` = 0)
        LEFT JOIN `country` cs
            ON cs.`id` = s.`country_id` AND s.`country_id` > 0
        LEFT JOIN `{TABLE}` c
            ON c.`order_awb_number_id` = a.`id`
        WHERE a.`is_deleted` = 0
            AND a.`number` <> ''
            AND (a.`number` LIKE 'YT%%' OR a.`number` LIKE 'TY%%' OR a.`number` LIKE 'SFC%%')
            AND (c.`id` IS NULL OR c.`lookup_status` = 'unreachable'
                 OR (c.`lookup_status` = 'failed' AND c.`lookup_attempts` < %s))
            {"AND a.`created_at` >= %s" if FROM_DATE else ""}
        ORDER BY a.`id` DESC
    """
    params = [MAX_RETRIES] + ([FROM_DATE] if FROM_DATE else [])

    with conn.cursor() as cursor:
        cursor.execute(sql, params)
        rows = cursor.fetchall()

    groups = {}
    for row in rows:
        group = groups.setdefault(row["number"], {
            "tracking": row["number"], "awb_rows": [], "attempts": 0, "country": "",
        })
        group["awb_rows"].append(row)
        group["attempts"] = max(group["attempts"], int(row["attempts"] or 0))
        group["country"] = group["country"] or (row["ship_country"] or "").strip().upper()

    return list(groups.values())


def not_required(classification):
    return {
        "classification": classification,
        "lookup_status": "not_required",
        "lookup_error": None,
        "needs_attention": 0,
    }


async def main():
    # Dry runs leave logs_db.crons alone, like the PHP crons' ?dry_run=1.
    cron = None
    if not DRY_RUN:
        cron = start_cron()
        if cron is None:
            return

    conn = None

    try:
        conn = db_connect()
        sync_deleted(conn)
        rows = load_records(conn)
        log.info("FROM_DATE=%s, %s numbers to process", FROM_DATE or "all", len(rows))

        stats = {
            "scanned": len(rows),
            "chc": 0,
            "standard": 0,
            "non_chc": 0,
            "not_applicable": 0,
            "not_checked": 0,
            "needs_attention": 0,
            "waiting": 0,
        }
        yunexpress = []

        # Rules that need no lookup, in the order the requirement gives them.
        for row in rows:
            number = row["tracking"]
            tracking = number.strip().upper()

            if row["country"] not in EU:
                save_records(conn, row["awb_rows"], number, not_required("Not applicable"))
                stats["not_applicable"] += 1
            elif tracking.startswith(("TY", "SFC")):
                save_records(conn, row["awb_rows"], number, not_required("CHC"))
                stats["chc"] += 1
            elif not tracking.startswith("YT"):
                save_records(conn, row["awb_rows"], number, not_required("Non-CHC"))
                stats["non_chc"] += 1
            else:
                yunexpress.append(row)

        batches = [yunexpress[i:i + BATCH_SIZE] for i in range(0, len(yunexpress), BATCH_SIZE)]
        stats["waiting"] = sum(len(b) for b in batches[MAX_REQUESTS:])

        if batches:
            async with async_playwright() as playwright:
                browser = await playwright.chromium.launch(headless=True)

                failed_requests = 0

                try:
                    for index, batch in enumerate(batches[:MAX_REQUESTS]):
                        if index and DELAY:
                            await asyncio.sleep(DELAY)

                        # Chromium gets slower and heavier over a long run; a fresh one every so often keeps it steady.
                        if index and RESTART_EVERY and index % RESTART_EVERY == 0:
                            browser = await restart_browser(playwright, browser)
                            log.info("Restarted Chromium after %s requests", index)

                        numbers = [row["tracking"].strip().upper() for row in batch]
                        log.info("Looking up %s YunExpress numbers", len(numbers))

                        try:
                            results, batch_error = await lookup_yuntrack(browser, numbers), None
                        except Exception as exc:
                            results, batch_error = {}, str(exc)
                            log.warning("YunExpress request failed: %s", batch_error)

                        # A dead Chromium says nothing about these numbers, so try them once on a fresh one.
                        if batch_error:
                            try:
                                browser = await restart_browser(playwright, browser)
                                results, batch_error = await lookup_yuntrack(browser, numbers), None
                                log.info("Relaunched Chromium and the request succeeded")
                            except Exception as exc:
                                results, batch_error = {}, str(exc)
                                log.warning("Request still failing after relaunching Chromium: %s", batch_error)

                        failed_requests = failed_requests + 1 if batch_error else 0

                        # Leave the rest for the next run rather than burning a retry on every number still to come.
                        if failed_requests >= MAX_FAILED_REQUESTS:
                            left = sum(len(b) for b in batches[index:MAX_REQUESTS])
                            stats["waiting"] += left
                            log.error("Stopped after %s failed requests in a row; %s numbers left for the next run.",
                                      failed_requests, left)
                            break

                        for row, tracking in zip(batch, numbers):
                            attempts = row["attempts"] + 1
                            result = results.get(tracking)

                            if result:
                                classification = "CHC" if result["product_code"].upper().endswith("-CHC") else "Standard"
                                # Classification follows productCode; a clearance service saying otherwise is flagged, an empty one is not.
                                mismatch = None
                                if result["clearance"] and (result["clearance"].upper() in CHC_CLEARANCE) != (classification == "CHC"):
                                    mismatch = (f"Mismatch: productCode {result['product_code']} but "
                                                f"actualClearanceService {result['clearance']}")
                                save_records(conn, row["awb_rows"], row["tracking"], {
                                    "product_code": result["product_code"],
                                    "actual_clearance_service": result["clearance"],
                                    "country_code": result["country_code"],
                                    "classification": classification,
                                    "lookup_status": "success",
                                    "lookup_attempts": attempts,
                                    "lookup_error": None,
                                    "needs_attention": int(bool(mismatch)),
                                })
                                stats["chc" if classification == "CHC" else "standard"] += 1
                                log.info("%s => %s %s %s (%s)", tracking, result["product_code"],
                                         result["clearance"], result["country_code"], classification)
                                if mismatch:
                                    stats["needs_attention"] += 1
                                    log.error("%s for %s; needs_attention set, check the booking.", mismatch, tracking)
                                continue

                            # Never Standard on a failed lookup. A request that never answered says nothing about
                            # the number, so it is left unreachable and every later run tries it again; only a real
                            # answer with no productCode counts towards MAX_RETRIES.
                            error = batch_error or "No productCode for this number in the yuntrack.com answer"
                            status = "unreachable" if batch_error else "failed"
                            needs_attention = int(attempts >= MAX_RETRIES)
                            save_records(conn, row["awb_rows"], row["tracking"], {
                                "classification": "Not checked",
                                "lookup_status": status,
                                "lookup_attempts": min(attempts, 250),
                                "lookup_error": error[:1000],
                                "needs_attention": needs_attention,
                            })
                            stats["not_checked"] += 1
                            log.warning("Lookup failed: %s, attempt %s/%s, %s (%s)",
                                        tracking, attempts, MAX_RETRIES, status, error)

                            if needs_attention:
                                stats["needs_attention"] += 1
                                log.error("Repeated failure for %s (%s); needs_attention set, investigate and notify "
                                          "the operations team.", tracking, status)

                finally:
                    try:
                        await browser.close()
                    except Exception:
                        pass

        log.info("Run summary: %s", json.dumps(stats))

    finally:
        if conn:
            conn.close()
        if cron:
            end_cron(cron)

if __name__ == "__main__":
    asyncio.run(main())
