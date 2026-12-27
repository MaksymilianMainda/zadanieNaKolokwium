import asyncio
import json
import logging
import os
import re
import shutil
from datetime import datetime
from zoneinfo import ZoneInfo

from scraper import run

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
SITE_DIR = os.path.join(BASE_DIR, "site")
DATA_DIR = os.path.join(SITE_DIR, "data")

SHIM = """<style>#refresh-btn { display: none; }</style>
<script>
(() => {
  const realFetch = window.fetch.bind(window);
  const file = (p, ext) => `data/${p.get('tok')}_${p.get('group') || 'all'}.${ext}`;
  const reply = body => Promise.resolve(new Response(body));
  window.fetch = (input, options) => {
    const url = new URL(input, location.origin);
    if (url.pathname === '/api/toks') return realFetch('data/toks.json', { cache: 'no-cache' });
    if (url.pathname === '/api/status') return reply('{"running":false,"remaining_seconds":0}');
    if (url.pathname === '/api/events') {
      return url.searchParams.get('tok')
        ? realFetch(file(url.searchParams, 'json'), { cache: 'no-cache' })
        : reply('[]');
    }
    return realFetch(input, options);
  };
  document.addEventListener('click', e => {
    const link = e.target.closest('#ics-download-btn');
    if (!link) return;
    e.preventDefault();
    const params = new URL(link.href).searchParams;
    if (params.get('tok')) location.href = file(params, 'ics');
  }, true);
  document.addEventListener('DOMContentLoaded', () => {
    const banner = document.createElement('p');
    banner.className = 'max-w-7xl mx-auto px-4 pb-2 text-xs text-zinc-500';
    banner.textContent = 'Zaktualizowano: __UPDATED__';
    document.querySelector('header').append(banner);
  });
})();
</script>
</head>"""


def save(name: str, data: bytes):
    with open(os.path.join(DATA_DIR, name), "wb") as f:
        f.write(data)


def export():
    from app import app

    client = app.test_client()
    shutil.rmtree(SITE_DIR, ignore_errors=True)
    os.makedirs(DATA_DIR)

    toks = client.get("/api/toks").get_json()
    if not toks:
        raise RuntimeError("No schedules to publish.")
    save("toks.json", json.dumps(toks, ensure_ascii=False).encode())

    for tok in toks:
        query = {"tok": tok["id"], "group": "all"}
        events = client.get("/api/events", query_string=query).get_json()
        numbers = set()
        for event in events:
            group = event["extendedProps"]["group"].lower().replace("ć", "c")
            numbers.update(re.findall(r"cw\s*(\d+)", group))

        for group in ["all", *(f"cw{n}" for n in numbers)]:
            query["group"] = group
            save(f"{tok['id']}_{group}.json", client.get("/api/events", query_string=query).data)
            save(f"{tok['id']}_{group}.ics", client.get("/api/calendar.ics", query_string=query).data)

    with open(os.path.join(BASE_DIR, "templates", "index.html"), encoding="utf-8") as f:
        page = f.read()
    updated = datetime.now(ZoneInfo("Europe/Warsaw")).strftime("%d.%m.%Y %H:%M")
    page = page.replace("</head>", SHIM.replace("__UPDATED__", updated), 1)
    with open(os.path.join(SITE_DIR, "index.html"), "w", encoding="utf-8") as f:
        f.write(page)
    logging.info(f"Site with {len(toks)} schedules written to {SITE_DIR}")


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")
    asyncio.run(run())
    export()