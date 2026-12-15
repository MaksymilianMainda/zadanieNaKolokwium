import os
import csv
import re
import logging
import threading
from datetime import datetime
from flask import Flask, jsonify, request, render_template, Response
from apscheduler.schedulers.background import BackgroundScheduler
import asyncio
from icalendar import Calendar, Event

logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')
logger = logging.getLogger(__name__)

try:
    from scraper import run as run_scraper
except ImportError:
    logger.warning("scraper.py not found. Background updates will be disabled.")
    run_scraper = None

app = Flask(__name__)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
MERGED_CSV_PATH = os.path.join(BASE_DIR, "harmonogram_all.csv")
LEGACY_CSV_PATH = os.path.join(BASE_DIR, "harmonogram.csv")
scraper_lock = threading.Lock()


def get_active_csv_path() -> str | None:
    if os.path.exists(MERGED_CSV_PATH):
        return MERGED_CSV_PATH
    if os.path.exists(LEGACY_CSV_PATH):
        return LEGACY_CSV_PATH
    return None


def execute_scraper():
    if not run_scraper:
        logger.warning("run_scraper is not available.")
        return False, "Moduł scrapera nie jest dostępny."

    if not scraper_lock.acquire(blocking=False):
        logger.info("Scraper is already running in another task.")
        return False, "Aktualizacja jest już w toku. Poczekaj na zakończenie poprzedniej."

    try:
        logger.info("Starting scraper execution...")
        asyncio.run(run_scraper())
        logger.info("Scraper execution finished successfully.")
        return True, "Harmonogram został pomyślnie zaktualizowany."
    except Exception as e:
        logger.error(f"Scraper execution failed: {e}")
        return False, str(e)
    finally:
        scraper_lock.release()


def parse_all_csv() -> tuple[list[dict], list[dict]]:
    csv_path = get_active_csv_path()
    if not csv_path:
        logger.warning("No CSV file found (neither harmonogram_all.csv nor harmonogram.csv).")
        return [], []

    events = []
    toks_map: dict[str, str] = {}
    current_date_by_tok: dict[str, str] = {}

    try:
        with open(csv_path, mode="r", encoding="utf-8-sig", errors="replace") as f:
            sample = f.read(2048)
            f.seek(0)
            delimiter = ";" if sample.count(";") >= sample.count(",") else ","
            reader = csv.reader(f, delimiter=delimiter)

            first_row = next(reader, None)
            if not first_row:
                return [], []

            is_merged = (
                len(first_row) >= 2
                and first_row[0].strip().lower() == "tokid"
                and first_row[1].strip().lower() == "nazwatoku"
            )

            rows_iter = [first_row] if not is_merged else []

            def iterate_rows():
                for r in rows_iter:
                    yield r
                for r in reader:
                    yield r

            for raw_row in iterate_rows():
                if not raw_row or not any(cell.strip() for cell in raw_row):
                    continue

                if is_merged:
                    if len(raw_row) < 3:
                        continue
                    tok_id = raw_row[0].strip()
                    tok_name = raw_row[1].strip() or tok_id
                    toks_map[tok_id] = tok_name
                    row = raw_row[2:]
                else:
                    tok_id = "default"
                    tok_name = "Domyślny"
                    toks_map[tok_id] = tok_name
                    row = raw_row

                cleaned_row = [cell.strip() for cell in row]
                while cleaned_row and cleaned_row[0] == "":
                    cleaned_row.pop(0)

                if not cleaned_row:
                    continue

                first_cell = cleaned_row[0]

                if "Data Zajec:" in first_cell or "Data Zajęć:" in first_cell:
                    match = re.search(r"(\d{4}\.\d{2}\.\d{2})", first_cell)
                    if match:
                        current_date_by_tok[tok_id] = match.group(1)
                    continue

                if first_cell.startswith("Plan dla toku") or first_cell.lower().startswith("czas od"):
                    continue

                current_date_str = current_date_by_tok.get(tok_id)
                if current_date_str and re.match(r"^\d{1,2}:\d{2}$", first_cell):
                    if len(cleaned_row) < 5:
                        continue

                    czas_od = cleaned_row[0].zfill(5)
                    czas_do = cleaned_row[1].zfill(5) if len(cleaned_row) > 1 and cleaned_row[1].strip() else czas_od
                    grupy = cleaned_row[3] if len(cleaned_row) > 3 else "N/A"
                    zajecia = cleaned_row[4] if len(cleaned_row) > 4 else "N/A"
                    raw_sala = cleaned_row[5] if len(cleaned_row) > 5 else ""
                    forma_zal = cleaned_row[6] if len(cleaned_row) > 6 else ""
                    uwagi = cleaned_row[7] if len(cleaned_row) > 7 else ""

                    is_canceled = "odwolane" in uwagi.lower() or "odwołane" in uwagi.lower()
                    is_lecture = "wyk" in grupy.lower()
                    is_distance = (
                        "distance learning" in uwagi.lower()
                        or "zdalnie" in uwagi.lower()
                        or "distance learning" in raw_sala.lower()
                    )

                    if raw_sala:
                        sala = raw_sala
                    elif is_distance:
                        sala = "Zdalnie (Distance learning)"
                    else:
                        sala = "Brak sali"

                    if is_canceled:
                        color = "#ef4444"
                        border_color = "#dc2626"
                        event_type = "canceled"
                        title = f"[ODWOŁANE] {zajecia}"
                    elif is_distance:
                        color = "#8b5cf6" if not is_lecture else "#6366f1"
                        border_color = "#7c3aed" if not is_lecture else "#4f46e5"
                        event_type = "distance"
                        title = f"{zajecia} ({sala})"
                    elif is_lecture:
                        color = "#0284c7"
                        border_color = "#0369a1"
                        event_type = "lecture"
                        title = f"{zajecia} ({sala})"
                    else:
                        color = "#0d9488"
                        border_color = "#0f766e"
                        event_type = "exercise"
                        title = f"{zajecia} ({sala})"

                    try:
                        date_formatted = current_date_str.replace(".", "-")
                        start_iso = f"{date_formatted}T{czas_od}:00"
                        end_iso = f"{date_formatted}T{czas_do}:00"

                        events.append({
                            "id": f"{tok_id}-{start_iso}-{zajecia}-{grupy}",
                            "title": title,
                            "start": start_iso,
                            "end": end_iso,
                            "backgroundColor": color,
                            "borderColor": border_color,
                            "className": f"event-{event_type}" + (" event-canceled" if is_canceled else ""),
                            "extendedProps": {
                                "tokId": tok_id,
                                "tokName": tok_name,
                                "subject": zajecia,
                                "group": grupy,
                                "room": sala,
                                "exam": forma_zal,
                                "notes": uwagi,
                                "isCanceled": is_canceled,
                                "isLecture": is_lecture,
                                "isDistance": is_distance,
                                "eventType": event_type,
                                "startTime": czas_od,
                                "endTime": czas_do,
                            },
                        })
                    except Exception as e:
                        logger.error(f"Error parsing row: {cleaned_row}, Error: {e}")
                        continue
    except Exception as e:
        logger.error(f"Error reading CSV file {csv_path}: {e}")

    unique_toks = sorted(
        [{"id": tid, "name": tname} for tid, tname in toks_map.items()],
        key=lambda x: x["name"].lower(),
    )
    return events, unique_toks


def filter_events(events: list[dict], unique_toks: list[dict], tok_id: str | None, selected_group: str) -> tuple[list[dict], str]:
    resolved_tok_name = "Wszystkie"

    if unique_toks:
        if not tok_id:
            tok_id = unique_toks[0]["id"]
            resolved_tok_name = unique_toks[0]["name"]
        elif tok_id.lower() != "all":
            matched = next((t for t in unique_toks if t["id"] == tok_id), None)
            if matched:
                resolved_tok_name = matched["name"]

    if tok_id and tok_id.lower() != "all":
        events = [ev for ev in events if ev["extendedProps"]["tokId"] == tok_id]

    if not selected_group or selected_group == "all":
        return events, resolved_tok_name

    match = re.search(r"\d+", selected_group)
    group_num = match.group(0) if match else ""
    filtered = []

    for ev in events:
        grp = ev["extendedProps"]["group"].lower().replace("ć", "c")
        is_lecture = "wyk" in grp
        if is_lecture or (group_num and f"cw{group_num}" in grp):
            filtered.append(ev)

    return filtered, resolved_tok_name


@app.route("/")
def index():
    return render_template("index.html")


@app.route("/api/toks", methods=["GET"])
def api_toks():
    _, unique_toks = parse_all_csv()
    return jsonify(unique_toks)


@app.route("/api/events", methods=["GET"])
def api_events():
    tok_id = request.args.get("tok", "").strip() or None
    selected_group = request.args.get("group", "").strip().lower()

    all_events, unique_toks = parse_all_csv()
    filtered, _ = filter_events(all_events, unique_toks, tok_id, selected_group)
    return jsonify(filtered)


@app.route("/api/calendar.ics", methods=["GET"])
def api_calendar_ics():
    tok_id = request.args.get("tok", "").strip() or None
    selected_group = request.args.get("group", "").strip().lower() or "all"

    all_events, unique_toks = parse_all_csv()
    filtered, tok_name = filter_events(all_events, unique_toks, tok_id, selected_group)

    cal = Calendar()
    cal.add("prodid", "-//DSW Timetable//atus.ovh//PL")
    cal.add("version", "2.0")
    cal.add("x-wr-calname", f"Plan DSW - {tok_name} ({selected_group.upper()})")
    cal.add("x-wr-timezone", "Europe/Warsaw")

    for ev in filtered:
        props = ev["extendedProps"]
        vevent = Event()

        status_prefix = "[ODWOŁANE] " if props.get("isCanceled") else ""
        vevent.add("summary", f"{status_prefix}{props['subject']} ({props['room']})")

        start_dt = datetime.fromisoformat(ev["start"])
        end_dt = datetime.fromisoformat(ev["end"])
        vevent.add("dtstart", start_dt)
        vevent.add("dtend", end_dt)
        vevent.add("location", props["room"])

        desc = [
            f"Tok: {props['tokName']}",
            f"Przedmiot: {props['subject']}",
            f"Typ: {'Wykład' if props.get('isLecture') else 'Ćwiczenia'}",
            f"Grupy: {props['group']}",
            f"Sala: {props['room']}",
        ]
        if props.get("exam"):
            desc.append(f"Forma zaliczenia: {props['exam']}")
        if props.get("notes"):
            desc.append(f"Uwagi: {props['notes']}")

        vevent.add("description", "\n".join(desc))
        vevent.add("uid", f"{ev['id']}@dsw.atus.ovh")
        cal.add_component(vevent)

    safe_tok_slug = re.sub(r"[^a-zA-Z0-9_-]+", "_", tok_id or "default")
    filename = f"plan_dsw_{safe_tok_slug}_{selected_group}.ics"
    return Response(
        cal.to_ical(),
        mimetype="text/calendar",
        headers={"Content-Disposition": f"attachment; filename={filename}"},
    )


@app.route("/api/refresh", methods=["POST"])
def api_refresh():
    success, message = execute_scraper()
    if success:
        return jsonify({"status": "success", "message": message}), 200
    elif "w toku" in message:
        return jsonify({"status": "info", "message": message}), 409
    else:
        return jsonify({"status": "error", "message": message}), 500


def update_schedule_job():
    logger.info("Running scheduled scraper update...")
    success, msg = execute_scraper()
    logger.info(f"Scheduled scraper update finished: success={success}, msg={msg}")


scheduler = BackgroundScheduler(daemon=True)
scheduler.add_job(func=update_schedule_job, trigger="interval", hours=3, id="schedule_update_job", replace_existing=True)
scheduler.start()

if not get_active_csv_path():
    logger.warning("harmonogram_all.csv not found at startup. Spawning initial scrape...")
    threading.Thread(target=execute_scraper, daemon=True).start()

if __name__ == "__main__":
    debug_mode = os.environ.get("FLASK_DEBUG", "False").lower() == "true"
    app.run(host="0.0.0.0", port=5000, debug=debug_mode)