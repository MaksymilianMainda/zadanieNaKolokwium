import asyncio
import logging
import os
import re
from datetime import datetime
from urllib.parse import urljoin

import pandas as pd
from playwright.async_api import async_playwright

logger = logging.getLogger(__name__)

BASE_URL = "https://harmonogramy.ideis.pl"
INDEX_URL = (
    "https://harmonogramy.ideis.pl/Plany/ZnajdzTok"
    "?TrybStudiowId=-1&WydzialId=5453&naborId=-1&kierunekId=&specjalnoscId="
)
CONCURRENCY = 5


def get_target_academic_years() -> list[str]:
    now = datetime.now()
    start_year = now.year if now.month >= 9 else now.year - 1
    return [f"{start_year}/{start_year + 1}", f"{start_year + 1}/{start_year + 2}"]


def sanitize_filename(raw_name: str, max_len: int = 140) -> str:
    name = re.sub(r"<!--.*?-->", "", raw_name, flags=re.DOTALL)
    name = re.sub(r"(\d{4})/(\d{4})", r"\1-\2", name.strip())
    name = re.sub(r"\s+", "_", name)
    name = re.sub(r'[\\/:*?"<>|]+', "_", name)
    name = re.sub(r"_+", "_", name).strip("_")
    return name[:max_len].rstrip("_")


def read_schedule_csv(path: str) -> pd.DataFrame | None:
    if not os.path.exists(path) or os.path.getsize(path) == 0:
        return None

    df = pd.read_csv(path, sep=None, engine="python", encoding="utf-8-sig")
    df = df.dropna(how="all")
    return None if df.empty else df


async def accept_cookies(page):
    try:
        accept_btn = page.locator('#modal-container button[name="Action"][value="Accept"]')
        await accept_btn.wait_for(state="visible", timeout=5000)
        await accept_btn.click()
        await page.wait_for_load_state("domcontentloaded", timeout=10000)
        logger.info("Cookie consent accepted.")
    except Exception:
        logger.debug("Cookie modal did not appear or was already dismissed.")


async def collect_tok_links(page, target_years: list[str]) -> list[dict]:
    logger.info(f"Navigating to index page: {INDEX_URL}")
    await page.goto(INDEX_URL, timeout=30000, wait_until="domcontentloaded")
    await accept_cookies(page)

    if "/Plany/ZnajdzTok" not in page.url:
        logger.info(f"Redirected to {page.url} after cookie consent. Returning to index page...")
        await page.goto(INDEX_URL, timeout=30000, wait_until="domcontentloaded")

    await page.wait_for_selector('a[href*="/Plany/PlanyTokow/"]', timeout=20000)

    discovered: dict[str, dict] = {}
    page_num = 1

    while True:
        logger.info(f"Scanning directory page {page_num}...")
        links = page.locator('a[href*="/Plany/PlanyTokow/"]')
        count = await links.count()

        page_has_any_year = False
        page_matches = 0

        for i in range(count):
            link = links.nth(i)
            href = await link.get_attribute("href")
            if not href:
                continue

            link_text = " ".join((await link.inner_text()).split())
            row_text = re.sub(
                r"<!--.*?-->",
                "",
                await link.locator("xpath=ancestor::tr[1]").inner_text(),
                flags=re.DOTALL,
            )
            row_text = " ".join(row_text.split())

            has_year_tag = bool(re.search(r"20\d{2}/20\d{2}", row_text))
            if has_year_tag:
                page_has_any_year = True

            matches_year = any(yr in row_text for yr in target_years)

            if not has_year_tag or matches_year:
                page_matches += 1
                tok_id = href.rstrip("/").split("/")[-1]
                label = link_text
                year_match = re.search(r"20\d{2}/20\d{2}\s*(?:Zima|Lato)?", row_text, re.I)
                if year_match and year_match.group(0).split()[0] not in label:
                    label = f"{label} {year_match.group(0).strip()}"

                discovered[tok_id] = {
                    "id": tok_id,
                    "name": label,
                    "url": urljoin(BASE_URL, href),
                }

        if page_has_any_year and page_matches == 0:
            logger.info(f"No matching years found on page {page_num}; stopping pagination.")
            break

        next_btn = page.locator("#gridViewZnajdzTok_DXPagerBottom_PBN:not(.dxp-disabledButton)")

        if await next_btn.count() > 0 and await next_btn.is_visible():
            first_href_before = await page.locator('a[href*="/Plany/PlanyTokow/"]').first.get_attribute("href")
            await next_btn.click()
            try:
                await page.wait_for_function(
                    """(prev) => {
                        const el = document.querySelector('a[href*="/Plany/PlanyTokow/"]');
                        return el && el.getAttribute('href') !== prev;
                    }""",
                    arg=first_href_before,
                    timeout=10000,
                )
                page_num += 1
            except Exception:
                logger.warning("Timed out waiting for next page to load; stopping pagination.")
                break
        else:
            break

    logger.info(f"Found {len(discovered)} matching groups for years {target_years}.")
    return list(discovered.values())


async def scrape_single_tok(page, tok: dict, raw_dir: str) -> pd.DataFrame | None:
    tok_id = tok["id"]
    await page.goto(tok["url"], timeout=30000, wait_until="domcontentloaded")
    await accept_cookies(page)

    if f"/Plany/PlanyTokow/{tok_id}" not in page.url:
        logger.info(f"[{tok_id}] Redirected to {page.url} after cookie consent. Returning to schedule...")
        await page.goto(tok["url"], timeout=30000, wait_until="domcontentloaded")

    raw_label = tok["name"]
    if not raw_label or raw_label.isdigit() or len(raw_label) < 5:
        for selector in ["h2", "h3", "h1", ".title", "#title"]:
            el = page.locator(selector).first
            if await el.count() > 0:
                heading_text = " ".join((await el.inner_text()).split())
                if len(heading_text) > 5:
                    raw_label = heading_text
                    tok["name"] = raw_label
                    break

    safe_name = sanitize_filename(raw_label) or tok_id
    save_path = os.path.join(raw_dir, f"harmonogram_{safe_name}.csv")
    temp_path = f"{save_path}.tmp"

    logger.info(f"[{tok_id}] Scraping: '{raw_label}' -> '{os.path.basename(save_path)}'")

    radio = page.locator("#RadioList_Termin3")
    label = page.locator('label[for="RadioList_Termin3"]')
    if await label.is_visible():
        await label.click()
    else:
        await radio.click(force=True)
    if not await radio.is_checked():
        await radio.check(force=True)

    async with page.expect_response(
        lambda r: "PlanyTokowGridCustom" in r.url and r.status == 200,
        timeout=30000,
    ):
        await page.locator("#SzukajLogout").click()

    await page.wait_for_timeout(800)

    async with page.expect_download(timeout=20000) as download_info:
        await page.get_by_role("link", name=re.compile(r"Zapisz jako Csv", re.I)).click()

    download = await download_info.value
    await download.save_as(temp_path)

    df = read_schedule_csv(temp_path)
    if df is None:
        if os.path.exists(temp_path):
            os.remove(temp_path)
        logger.warning(f"[{tok_id}] Schedule empty. Skipping.")
        return None

    os.replace(temp_path, save_path)
    df.insert(0, "NazwaToku", tok["name"])
    df.insert(0, "TokId", tok["id"])
    logger.info(f"[{tok_id}] Saved {len(df)} rows -> {save_path}")
    return df


async def worker(semaphore: asyncio.Semaphore, context, tok: dict, raw_dir: str) -> pd.DataFrame | None:
    async with semaphore:
        page = await context.new_page()
        try:
            for attempt in range(1, 3):
                try:
                    return await scrape_single_tok(page, tok, raw_dir)
                except Exception as e:
                    if attempt == 1:
                        logger.warning(f"[{tok['id']}] Attempt 1 failed ({e}); retrying...")
                    else:
                        logger.error(f"[{tok['id']}] Failed to scrape {tok['name']}: {e}")
            return None
        finally:
            await page.close()


def merge_dataframes(frames: list[pd.DataFrame], merged_path: str):
    if not frames:
        logger.warning("No DataFrames to merge.")
        return

    temp_merged = f"{merged_path}.tmp"
    merged_df = pd.concat(frames, ignore_index=True)
    merged_df.to_csv(temp_merged, index=False, encoding="utf-8-sig")
    os.replace(temp_merged, merged_path)
    logger.info(f"Master CSV ({len(merged_df)} rows) written to: {merged_path}")


async def run():
    base_dir = os.path.dirname(os.path.abspath(__file__))
    raw_dir = os.path.join(base_dir, "harmonogramy_raw")
    merged_path = os.path.join(base_dir, "harmonogram_all.csv")
    os.makedirs(raw_dir, exist_ok=True)

    target_years = get_target_academic_years()
    logger.info(f"Starting full-school scraper for academic years: {target_years} (concurrency={CONCURRENCY})")

    async with async_playwright() as p:
        browser = await p.chromium.launch(
            headless=False,
            args=["--no-sandbox", "--disable-setuid-sandbox", "--disable-dev-shm-usage"],
        )
        context = await browser.new_context(
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
            ),
            viewport={"width": 1280, "height": 800},
            accept_downloads=True,
        )
        index_page = await context.new_page()

        try:
            toks = await collect_tok_links(index_page, target_years)
            await index_page.close()

            semaphore = asyncio.Semaphore(CONCURRENCY)
            tasks = [worker(semaphore, context, tok, raw_dir) for tok in toks]
            results = await asyncio.gather(*tasks)

            frames = [df for df in results if df is not None]
            merge_dataframes(frames, merged_path)
            logger.info(f"Done! Scraped {len(frames)}/{len(toks)} groups.")

        finally:
            await browser.close()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")
    asyncio.run(run())