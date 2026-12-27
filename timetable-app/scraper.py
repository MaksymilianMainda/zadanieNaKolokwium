import asyncio
import csv
import glob
import io
import logging
import os
import re
from datetime import datetime
from urllib.parse import urljoin

from playwright.async_api import async_playwright

import profiler
from profiler import span

logger = logging.getLogger(__name__)

SHOW_BROWSER = False
CONCURRENCY = 3
ATTEMPTS = 3
TIMEOUT_SECONDS = 300

BASE_URL = "https://harmonogramy.ideis.pl"
INDEX_URL = (
    f"{BASE_URL}/Plany/ZnajdzTok"
    "?TrybStudiowId=-1&WydzialId=5453&naborId=-1&kierunekId=&specjalnoscId="
)
LINK_SELECTOR = 'a[href*="/Plany/PlanyTokow/"]'
HEADLESS = SHOW_BROWSER
TIMEOUT_MS = TIMEOUT_SECONDS * 1000
MAX_FAILED_RATIO = 0.5

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
RAW_DIR = os.path.join(BASE_DIR, "harmonogramy_raw")
MERGED_PATH = os.path.join(BASE_DIR, "harmonogram_all.csv")
TRACE_PATH = os.path.join(BASE_DIR, "trace.json")


def get_target_academic_years() -> list[str]:
    now = datetime.now()
    start = now.year if now.month >= 9 else now.year - 1
    return [f"{start}/{start + 1}", f"{start + 1}/{start + 2}"]


def clean_text(text: str) -> str:
    return " ".join(re.sub(r"<!--.*?-->", "", text, flags=re.DOTALL).split())


def sanitize_filename(raw_name: str, max_len: int = 100) -> str:
    name = re.sub(r"(\d{4})/(\d{4})", r"\1-\2", clean_text(raw_name))
    name = re.sub(r'[\\/:*?"<>|\s]+', "_", name)
    return re.sub(r"_+", "_", name)[:max_len].strip("_")


def read_schedule(path: str) -> list[str]:
    with open(path, "rb") as f:
        data = f.read()
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = data.decode("cp1250", errors="replace")

    delimiter = ";" if ";" in text else ","
    lines = []
    has_classes = False
    for row in csv.reader(io.StringIO(text, newline=""), delimiter=delimiter):
        cells = [" ".join(c.split()) for c in row]
        first = next((c for c in cells if c), None)
        if first is None:
            continue
        has_classes = has_classes or bool(re.match(r"\d{1,2}:\d{2}", first))
        buffer = io.StringIO()
        csv.writer(buffer, delimiter=delimiter, lineterminator="").writerow(cells)
        lines.append(buffer.getvalue())
    return lines if has_classes else []


def cached_files(tok_id: str) -> list[str]:
    return glob.glob(os.path.join(RAW_DIR, f"*_{glob.escape(tok_id)}.csv"))


async def block_assets(route):
    if route.request.resource_type in {"image", "media", "font"}:
        await route.abort()
    else:
        await route.continue_()


async def accept_cookies(page, timeout: int = 5000) -> bool:
    button = page.locator('#modal-container button[name="Action"][value="Accept"]')
    try:
        await button.wait_for(state="visible", timeout=timeout)
    except Exception:
        return False
    async with page.expect_navigation(wait_until="domcontentloaded", timeout=TIMEOUT_MS):
        await button.click()
    return True


async def open_page(page, url: str, cookie_timeout: int):
    with span("goto"):
        await page.goto(url, timeout=TIMEOUT_MS, wait_until="domcontentloaded")
    with span("cookies"):
        accepted = await accept_cookies(page, cookie_timeout)
    if accepted:
        with span("goto"):
            await page.goto(url, timeout=TIMEOUT_MS, wait_until="domcontentloaded")


async def collect_tok_links(context, target_years: list[str]) -> list[dict]:
    page = await context.new_page()
    discovered: dict[str, dict] = {}
    try:
        await open_page(page, INDEX_URL, 5000)
        await page.wait_for_selector(LINK_SELECTOR, timeout=TIMEOUT_MS)
        page_num = 1

        while True:
            logger.info(f"Scanning directory page {page_num}...")
            rows = await page.eval_on_selector_all(
                LINK_SELECTOR,
                """links => links.map(a => ({
                    href: a.getAttribute('href'),
                    text: a.innerText,
                    row: (a.closest('tr') || a).innerText
                }))""",
            )

            for row in rows:
                row_text = clean_text(row["row"])
                years = re.findall(r"20\d{2}/20\d{2}", row_text)
                if years and not set(years) & set(target_years):
                    continue

                tok_id = row["href"].rstrip("/").split("/")[-1]
                label = clean_text(row["text"])
                term = re.search(r"(20\d{2}/20\d{2})\s*(?:Zima|Lato)?", row_text, re.I)
                if term and term.group(1) not in label:
                    label = f"{label} {term.group(0).strip()}"

                discovered[tok_id] = {
                    "id": tok_id,
                    "name": label,
                    "url": urljoin(BASE_URL, row["href"]),
                }

            next_btn = page.locator("#gridViewZnajdzTok_DXPagerBottom_PBN:not(.dxp-disabledButton)")
            if not (await next_btn.count() and await next_btn.is_visible()):
                break

            await next_btn.click()
            await page.wait_for_function(
                """([selector, prev]) => {
                    const el = document.querySelector(selector);
                    return el && el.getAttribute('href') !== prev;
                }""",
                arg=[LINK_SELECTOR, rows[0]["href"]],
                timeout=TIMEOUT_MS,
            )
            page_num += 1
    finally:
        await page.close()

    logger.info(f"Found {len(discovered)} groups for {target_years}.")
    return list(discovered.values())


async def scrape_single_tok(page, tok: dict) -> list[str]:
    tok_id = tok["id"]
    await open_page(page, tok["url"], 1000)

    if len(tok["name"]) < 5 or tok["name"].isdigit():
        for selector in ["h2", "h3", "h1", ".title", "#title"]:
            heading = page.locator(selector).first
            if await heading.count():
                text = clean_text(await heading.inner_text())
                if len(text) > 5:
                    tok["name"] = text
                    break

    with span("select_term"):
        radio = page.locator("#RadioList_Termin3")
        label = page.locator('label[for="RadioList_Termin3"]')
        if await label.is_visible():
            await label.click()
        if not await radio.is_checked():
            await radio.check(force=True)

    with span("search"):
        async with page.expect_response(
            lambda r: "PlanyTokowGridCustom" in r.url and r.status == 200, timeout=TIMEOUT_MS
        ):
            await page.locator("#SzukajLogout").click()

    with span("loading_panel"):
        try:
            await page.locator("#gridViewPlanyTokow_LPV").wait_for(state="hidden", timeout=TIMEOUT_MS)
        except Exception:
            logger.debug(f"[{tok_id}] Loading panel still visible.")

    if await page.locator("#gridViewPlanyTokow_DXEmptyRow").is_visible():
        for path in cached_files(tok_id):
            os.remove(path)
        logger.info(f"[{tok_id}] No data.")
        return []

    with span("export_csv"):
        async with page.expect_download(timeout=TIMEOUT_MS) as info:
            await page.get_by_role("link", name=re.compile(r"Zapisz jako Csv", re.I)).click()
        download = await info.value

    temp_path = os.path.join(RAW_DIR, f"{tok_id}.tmp")
    try:
        with span("save_parse"):
            await download.save_as(temp_path)
            lines = read_schedule(temp_path)
        if not lines:
            raise ValueError("downloaded CSV contains no classes")

        name = sanitize_filename(tok["name"])
        save_path = os.path.join(RAW_DIR, f"harmonogram_{name}_{tok_id}.csv")
        for path in cached_files(tok_id):
            os.remove(path)
        os.replace(temp_path, save_path)
    finally:
        if os.path.exists(temp_path):
            os.remove(temp_path)

    logger.info(f"[{tok_id}] Saved {len(lines)} lines.")
    return lines


async def worker(lanes: asyncio.Queue, context, tok: dict) -> tuple[dict, list[str], bool]:
    slot = await lanes.get()
    profiler.lane.set(slot)
    try:
        for attempt in range(1, ATTEMPTS + 1):
            page = await context.new_page()
            try:
                with span("group", tok=tok["id"], attempt=attempt):
                    return tok, await scrape_single_tok(page, tok), True
            except Exception as e:
                logger.warning(f"[{tok['id']}] Attempt {attempt}/{ATTEMPTS} failed: {e}")
            finally:
                await page.close()
            if attempt < ATTEMPTS:
                with span("retry_sleep"):
                    await asyncio.sleep(2 ** attempt)

        cached = cached_files(tok["id"])
        logger.error(f"[{tok['id']}] Failed, {'using cached data' if cached else 'no cache'}.")
        return tok, read_schedule(cached[0]) if cached else [], False
    finally:
        lanes.put_nowait(slot)


def write_merged(results: list[tuple[dict, list[str], bool]]):
    rows = [(tok["id"], tok["name"], line) for tok, lines, _ in results for line in lines]
    if not rows:
        raise RuntimeError("No schedule data scraped; keeping the previous CSV.")

    temp_path = f"{MERGED_PATH}.tmp"
    with open(temp_path, "w", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(["TokId", "NazwaToku", "raw_line"])
        writer.writerows(rows)
    os.replace(temp_path, MERGED_PATH)
    logger.info(f"Master CSV ({len(rows)} lines) written to {MERGED_PATH}")


async def run():
    os.makedirs(RAW_DIR, exist_ok=True)
    target_years = get_target_academic_years()
    logger.info(f"Scraping {target_years} (concurrency={CONCURRENCY})")

    async with async_playwright() as p:
        with span("launch"):
            browser = await p.chromium.launch(
                headless=HEADLESS,
                args=["--no-sandbox", "--disable-dev-shm-usage"],
            )
        try:
            context = await browser.new_context(
                viewport={"width": 1280, "height": 800},
                accept_downloads=True,
            )
            context.set_default_timeout(TIMEOUT_MS)
            await context.route("**/*", block_assets)

            with span("index"):
                toks = await collect_tok_links(context, target_years)
            if not toks:
                raise RuntimeError("No groups found; the site layout may have changed.")

            lanes = asyncio.Queue()
            for slot in range(1, CONCURRENCY + 1):
                lanes.put_nowait(slot)
            results = await asyncio.gather(*(worker(lanes, context, t) for t in toks))
        finally:
            await browser.close()
            profiler.save(TRACE_PATH)

    failed = sum(not ok for _, _, ok in results)
    if failed > len(results) * MAX_FAILED_RATIO:
        raise RuntimeError(f"{failed}/{len(results)} groups failed; keeping the previous CSV.")

    write_merged(results)
    logger.info(f"Done: {len(results) - failed} OK, {failed} failed.")


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")
    asyncio.run(run())
