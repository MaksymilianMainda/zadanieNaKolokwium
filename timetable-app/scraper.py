import asyncio
import csv
import logging
import os
import re
from datetime import datetime
from urllib.parse import urljoin

from playwright.async_api import async_playwright

logger = logging.getLogger(__name__)

BASE_URL = "https://harmonogramy.ideis.pl"
INDEX_URL = "https://harmonogramy.ideis.pl/Plany/ZnajdzTok?TrybStudiowId=-1&WydzialId=5453&naborId=-1&kierunekId=&specjalnoscId="


def get_target_academic_years() -> list[str]:
    now = datetime.now()
    current_start_year = now.year if now.month >= 9 else now.year - 1
    next_start_year = current_start_year + 1
    return [
        f"{current_start_year}/{current_start_year + 1}",
        f"{next_start_year}/{next_start_year + 1}",
    ]


def sanitize_filename(raw_name: str, max_len: int = 140) -> str:
    name = re.sub(r"<!--.*?-->", "", raw_name, flags=re.DOTALL)
    name = re.sub(r"(\d{4})/(\d{4})", r"\1-\2", name.strip())
    name = re.sub(r"\s+", "_", name)
    name = re.sub(r'[\\/:*?"<>|]+', "_", name)
    name = re.sub(r"_+", "_", name).strip("_")
    return name[:max_len].rstrip("_")


async def accept_cookies(page):
    try:
        cookie_btn = page.locator("#cookieConsentModal button", has_text=re.compile(r"Zezw", re.I))
        if await cookie_btn.is_visible(timeout=2500):
            await cookie_btn.click()
            await page.wait_for_selector("#cookieConsentModal", state="hidden", timeout=3000)
            logger.info("Cookie consent accepted.")
    except Exception:
        pass


async def collect_tok_links(page, target_years: list[str]) -> list[dict]:
    logger.info(f"Navigating to index page: {INDEX_URL}")
    await page.goto(INDEX_URL, timeout=30000, wait_until="domcontentloaded")
    await accept_cookies(page)

    await page.wait_for_selector('a[href*="/Plany/PlanyTokow/"]', timeout=20000)

    discovered = {}
    page_num = 1

    while True:
        logger.info(f"Scanning directory page {page_num}...")
        links = page.locator('a[href*="/Plany/PlanyTokow/"]')
        link_count = await links.count()

        for i in range(link_count):
            link = links.nth(i)
            href = await link.get_attribute("href")
            if not href:
                continue

            link_text = " ".join((await link.inner_text()).split())

            row = link.locator("xpath=ancestor::tr[1]")
            row_text = re.sub(r"<!--.*?-->", "", await row.inner_text(), flags=re.DOTALL)
            row_text = " ".join(row_text.split())

            has_year_tag = bool(re.search(r"20\d{2}/20\d{2}", row_text))
            matches_year = any(yr in row_text for yr in target_years)

            if not has_year_tag or matches_year:
                full_url = urljoin(BASE_URL, href)
                tok_id = href.rstrip("/").split("/")[-1]

                label = link_text
                year_match = re.search(r"20\d{2}/20\d{2}\s*(?:Zima|Lato)?", row_text, re.I)
                if year_match and year_match.group(0).split()[0] not in label:
                    label = f"{label} {year_match.group(0).strip()}"

                discovered[tok_id] = {
                    "id": tok_id,
                    "name": label,
                    "url": full_url,
                }

        next_btn = page.locator(
            '.dxp-button[onclick*="PBN"]:not(.dxp-disabledButton), '
            'a[title*="Następna"], '
            'td.dxpButton_Metropolis:has-text(">"):not(.dxpDisabledButton_Metropolis)'
        ).first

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
                break
        else:
            break

    logger.info(f"Found {len(discovered)} matching groups for years {target_years}.")
    return list(discovered.values())


async def scrape_single_tok(page, tok: dict, raw_dir: str) -> str | None:

    tok_id = tok["id"]
    await page.goto(tok["url"], timeout=30000, wait_until="domcontentloaded")

    raw_label = tok["name"]
    if not raw_label or raw_label.isdigit() or len(raw_label) < 5:
        for selector in ["h2", "h3", "h1", ".title", "#title"]:
            el = page.locator(selector).first
            if await el.count() > 0:
                heading_text = " ".join((await el.inner_text()).split())
                if heading_text and len(heading_text) > 5:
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

    if not os.path.exists(temp_path) or os.path.getsize(temp_path) == 0:
        raise ValueError(f"[{tok_id}] Downloaded file is empty.")

    with open(temp_path, "r", encoding="utf-8-sig", errors="ignore") as f:
        lines = [line.strip() for line in f if line.strip()]

    if len(lines) < 2:
        os.remove(temp_path)
        logger.warning(f"[{tok_id}] Schedule empty ({len(lines)} lines). Skipping.")
        return None

    os.replace(temp_path, save_path)
    logger.info(f"[{tok_id}] Saved {len(lines)} lines -> {save_path}")
    return save_path


def merge_csvs(downloaded_items: list[tuple[dict, str]], merged_path: str):
    if not downloaded_items:
        logger.warning("No CSV files to merge.")
        return

    temp_merged = f"{merged_path}.tmp"
    header_written = False

    with open(temp_merged, "w", encoding="utf-8-sig", newline="") as out_f:
        writer = None

        for tok, csv_path in downloaded_items:
            with open(csv_path, "r", encoding="utf-8-sig", errors="ignore") as in_f:
                sample = in_f.read(2048)
                in_f.seek(0)
                delimiter = ";" if sample.count(";") >= sample.count(",") else ","

                if writer is None:
                    writer = csv.writer(out_f, delimiter=delimiter)

                reader = csv.reader(in_f, delimiter=delimiter)
                rows = [r for r in reader if any(cell.strip() for cell in r)]
                if not rows:
                    continue

                header, data_rows = rows[0], rows[1:]
                if not header_written:
                    writer.writerow(["TokId", "NazwaToku", *header])
                    header_written = True

                for r in data_rows:
                    writer.writerow([tok["id"], tok["name"], *r])

    os.replace(temp_merged, merged_path)
    logger.info(f"Master CSV written to: {merged_path}")


async def run():
    base_dir = os.path.dirname(os.path.abspath(__file__))
    raw_dir = os.path.join(base_dir, "harmonogramy_raw")
    merged_path = os.path.join(base_dir, "harmonogram_all.csv")
    os.makedirs(raw_dir, exist_ok=True)

    target_years = get_target_academic_years()
    logger.info(f"Starting full-school scraper for academic years: {target_years}")

    async with async_playwright() as p:
        browser = await p.chromium.launch(
            headless=True,
            args=["--no-sandbox", "--disable-setuid-sandbox", "--disable-dev-shm-usage"],
        )
        context = await browser.new_context(
            user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
            viewport={"width": 1280, "height": 800},
        )
        page = await context.new_page()

        try:
            toks = await collect_tok_links(page, target_years)
            successful = []

            for tok in toks:
                try:
                    csv_path = await scrape_single_tok(page, tok, raw_dir)
                    if csv_path:
                        successful.append((tok, csv_path))
                except Exception as e:
                    logger.error(f"[{tok['id']}] Failed to scrape {tok['name']}: {e}")

            merge_csvs(successful, merged_path)
            logger.info(f"Done! Scraped {len(successful)}/{len(toks)} groups.")

        finally:
            await browser.close()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")
    asyncio.run(run())