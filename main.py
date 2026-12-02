
import os
import json
import logging
from pathlib import Path
from datetime import datetime, timezone, timedelta
from collections import defaultdict

import requests

# =========================================================
# NEXUS ADVANCED WRONG LINE ENGINE
# ALL AVAILABLE COMPETITIONS | PREMATCH PRIORITY
# =========================================================

BASE = Path(__file__).parent
DATA = BASE / "data"
DATA.mkdir(exist_ok=True)
STATE_FILE = DATA / "state.json"

API_KEY = os.getenv("ODDS_API_KEY", "").strip()
BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()

REGIONS = os.getenv("ODDS_REGIONS", "eu,uk").strip()
MARKETS = "h2h,spreads,totals"
BASE_URL = "https://api.the-odds-api.com/v4"

MIN_DROP_PERCENT = 10.0
MIN_MOVING_BOOKMAKERS = 3
MAX_ALERTS_PER_RUN = 5
MAX_COMPARISON_AGE_MINUTES = 30
ALERT_COOLDOWN_HOURS = 6
REQUEST_TIMEOUT = 30

COUNTRIES = {
    "CM": ["cameroon"],
    "UG": ["uganda"],
    "MX": ["mexico"],
    "IN": ["india"],
    "ID": ["indonesia"],
    "CO": ["colombia"],
    "PY": ["paraguay"],
}

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s",
)
LOG = logging.getLogger("NEXUS")


def utc_now():
    return datetime.now(timezone.utc)


def parse_time(value):
    if not value:
        return None

    try:
        result = datetime.fromisoformat(
            str(value).replace("Z", "+00:00")
        )

        if result.tzinfo is None:
            result = result.replace(tzinfo=timezone.utc)

        return result

    except (TypeError, ValueError):
        return None


def load_state():
    try:
        state = json.loads(
            STATE_FILE.read_text(encoding="utf-8")
        )

        if not isinstance(state, dict):
            state = {}

    except (OSError, ValueError, TypeError):
        state = {}

    state.setdefault("prices", {})
    state.setdefault("alerts", {})

    return state


def save_state(state):
    DATA.mkdir(exist_ok=True)

    STATE_FILE.write_text(
        json.dumps(state, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )


# =========================================================
# API
# =========================================================

def api_get(path, params=None):
    if not API_KEY:
        raise RuntimeError("Missing ODDS_API_KEY.")

    query = dict(params or {})
    query["apiKey"] = API_KEY

    response = requests.get(
        BASE_URL + path,
        params=query,
        timeout=REQUEST_TIMEOUT,
    )

    if response.status_code == 401:
        raise RuntimeError("Invalid Odds API key.")

    if response.status_code == 429:
        raise RuntimeError(
            "Odds API rate limit or credits exhausted."
        )

    response.raise_for_status()

    LOG.info(
        "API credits: remaining=%s | used=%s",
        response.headers.get("x-requests-remaining", "?"),
        response.headers.get("x-requests-used", "?"),
    )

    return response.json()


# =========================================================
# ALL COMPETITIONS - ACTIVE AND INACTIVE
# =========================================================

def get_allowed_competitions():
    sports = api_get("/sports", {"all": "true"})

    if not isinstance(sports, list):
        raise RuntimeError(
            "Unexpected response from Odds API sports endpoint."
        )

    allowed = []
    seen = set()

    for sport in sports:
        if not isinstance(sport, dict):
            continue

        key = str(sport.get("key", "")).lower().strip()
        title = str(sport.get("title", key)).strip()

        searchable = (key + " " + title).lower()

        if not key.startswith("soccer_"):
            continue

        # IMPORTANT:
        # Do not filter by active status.
        # We want every listed competition for the countries.

        for country, aliases in COUNTRIES.items():

            if any(alias in searchable for alias in aliases):

                if key not in seen:
                    allowed.append({
                        "key": key,
                        "title": title,
                        "country": country,
                        "active": bool(sport.get("active", False)),
                    })

                    seen.add(key)

                break

    allowed.sort(
        key=lambda item: (
            not item["active"],
            item["country"],
            item["title"].lower(),
        )
    )

    LOG.info(
        "All matching competitions found: %d",
        len(allowed),
    )

    for item in allowed:
        LOG.info(
            "COMPETITION: %s | %s | active=%s | %s",
            item["country"],
            item["title"],
            item["active"],
            item["key"],
        )

    return allowed


# =========================================================
# TELEGRAM
# =========================================================

def telegram(message):
    if not BOT_TOKEN or not CHAT_ID:
        raise RuntimeError(
            "Missing Telegram GitHub Secrets."
        )

    url = (
        f"https://api.telegram.org/"
        f"bot{BOT_TOKEN}/sendMessage"
    )

    response = requests.post(
        url,
        json={
            "chat_id": CHAT_ID,
            "text": message,
            "disable_web_page_preview": True,
        },
        timeout=REQUEST_TIMEOUT,
    )

    response.raise_for_status()

    result = response.json()

    if not result.get("ok"):
        raise RuntimeError(
            f"Telegram error: {result}"
        )


# =========================================================
# EVENT STATUS
# =========================================================

def get_event_status(event):
    kickoff = parse_time(event.get("commence_time"))

    if kickoff is None:
        return "UNKNOWN"

    if kickoff > utc_now():
        return "PREMATCH"

    return "LIVE"


# =========================================================
# ODDS EXTRACTION
# =========================================================

def get_market_rows(event):
    rows = []

    for bookmaker in event.get("bookmakers", []):

        book_name = (
            bookmaker.get("title")
            or bookmaker.get("key")
            or "Unknown"
        )

        book_key = (
            bookmaker.get("key")
            or book_name
        )

        for market in bookmaker.get("markets", []):

            market_key = market.get("key", "")

            for outcome in market.get("outcomes", []):

                price = outcome.get("price")

                if not isinstance(price, (int, float)):
                    continue

                if price <= 1:
                    continue

                rows.append({
                    "book": book_name,
                    "book_key": book_key,
                    "market": market_key,
                    "point": outcome.get("point"),
                    "name": outcome.get("name", ""),
                    "description": outcome.get("description", ""),
                    "price": float(price),
                })

    return rows


def make_price_key(event_id, row):
    return "|".join([
        str(event_id),
        str(row["market"]),
        str(row["point"]),
        str(row["name"]),
        str(row["description"]),
        str(row["book_key"]),
    ])


def make_selection_key(event_id, row):
    return "|".join([
        str(event_id),
        str(row["market"]),
        str(row["point"]),
        str(row["name"]),
        str(row["description"]),
    ])


# =========================================================
# MOVEMENT DETECTION
# =========================================================

def detect_movements(event, competition, rows, state):

    now = utc_now()

    event_id = str(event.get("id", ""))

    home = event.get("home_team", "?")
    away = event.get("away_team", "?")

    match = f"{home} vs {away}"

    event_status = get_event_status(event)

    selections = defaultdict(list)

    for row in rows:
        key = make_selection_key(event_id, row)
        selections[key].append(row)

    alerts = []

    for selection_key, selection_rows in selections.items():

        movements = []

        for row in selection_rows:

            price_key = make_price_key(event_id, row)

            previous = state["prices"].get(price_key)

            old_price = (
                previous.get("price")
                if previous else None
            )

            old_time = (
                parse_time(previous.get("timestamp"))
                if previous else None
            )

            if (
                old_price is not None
                and old_time is not None
                and old_price > 1
            ):

                age = now - old_time

                if (
                    timedelta(0)
                    <= age
                    <= timedelta(
                        minutes=MAX_COMPARISON_AGE_MINUTES
                    )
                ):

                    drop = (
                        (old_price - row["price"])
                        / old_price
                    ) * 100

                    if drop >= MIN_DROP_PERCENT:

                        movements.append({
                            "book": row["book"],
                            "book_key": row["book_key"],
                            "old": old_price,
                            "new": row["price"],
                            "drop": drop,
                        })

            # Save latest odds for next scan.
            state["prices"][price_key] = {
                "price": row["price"],
                "timestamp": now.isoformat(),
            }

        unique_books = {
            movement["book_key"]
            for movement in movements
        }

        if len(unique_books) < MIN_MOVING_BOOKMAKERS:
            continue

        movements.sort(
            key=lambda item: item["drop"],
            reverse=True,
        )

        representative = selection_rows[0]

        line_value = representative["point"]

        line_text = (
            str(line_value)
            if line_value is not None
            else "-"
        )

        movement_text = "\n".join(
            f'• {item["book"]}: '
            f'{item["old"]:.2f} → {item["new"]:.2f} '
            f'(-{item["drop"]:.1f}%)'
            for item in movements[:10]
        )

        strongest = movements[0]["drop"]

        status_label = (
            "🟢 PREMATCH"
            if event_status == "PREMATCH"
            else "🔴 LIVE"
            if event_status == "LIVE"
            else "⚪ STATUS UNKNOWN"
        )

        message = (
            "🚨 NEXUS CONFIRMED WRONG LINE\n\n"
            f"{status_label}\n"
            f"Country: {competition['country']}\n"
            f"Competition: {competition['title']}\n"
            f"Match: {match}\n"
            f"Market: {representative['market']}\n"
            f"Line: {line_text}\n"
            f"Selection: {representative['name']}\n\n"
            f"Confirmed bookmakers: {len(unique_books)}\n"
            f"Strongest drop: {strongest:.1f}%\n\n"
            f"BOOKMAKER MOVEMENTS:\n"
            f"{movement_text}\n\n"
            f"Checked: {now.strftime('%H:%M:%S UTC')}\n"
            "⚠️ Market movement is not a guaranteed bet."
        )

        alerts.append({
            "selection_key": selection_key,
            "message": message,
            "priority": strongest,
            "status": event_status,
        })

    return alerts


# =========================================================
# CLEAN OLD STATE
# =========================================================

def clean_state(state, now):

    cutoff = now - timedelta(days=7)

    cleaned_prices = {}

    for key, value in state["prices"].items():

        timestamp = parse_time(
            value.get("timestamp")
        )

        if timestamp and timestamp >= cutoff:
            cleaned_prices[key] = value

    state["prices"] = cleaned_prices

    if len(state["alerts"]) > 3000:
        state["alerts"] = dict(
            list(state["alerts"].items())[-2000:]
        )


# =========================================================
# MAIN
# =========================================================

def run():

    LOG.info("NEXUS ADVANCED WRONG LINE ENGINE STARTING")

    LOG.info(
        "Countries: Cameroon, Uganda, Mexico, India, "
        "Indonesia, Colombia, Paraguay"
    )

    LOG.info(
        "Prematch priority: ENABLED | Live: ENABLED"
    )

    LOG.info(
        "Rules: drop >= %.1f%% | bookmakers >= %d | "
        "comparison <= %d minutes",
        MIN_DROP_PERCENT,
        MIN_MOVING_BOOKMAKERS,
        MAX_COMPARISON_AGE_MINUTES,
    )

    state = load_state()

    competitions = get_allowed_competitions()

    if not competitions:
        LOG.warning(
            "No matching competitions found in Odds API catalog."
        )
        save_state(state)
        return

    all_alerts = []

    total_events = 0
    successful_competitions = 0

    for index, competition in enumerate(
        competitions,
        start=1,
    ):

        LOG.info(
            "Scanning %d/%d: %s (%s)",
            index,
            len(competitions),
            competition["title"],
            competition["country"],
        )

        try:

            events = api_get(
                f'/sports/{competition["key"]}/odds',
                {
                    "regions": REGIONS,
                    "markets": MARKETS,
                    "oddsFormat": "decimal",
                    "dateFormat": "iso",
                },
            )

            if not isinstance(events, list):
                LOG.warning(
                    "%s returned unexpected data.",
                    competition["title"],
                )
                continue

            successful_competitions += 1
            total_events += len(events)

            prematch_count = 0
            live_count = 0

            for event in events:

                status = get_event_status(event)

                if status == "PREMATCH":
                    prematch_count += 1
                elif status == "LIVE":
                    live_count += 1

                rows = get_market_rows(event)

                if rows:
                    all_alerts.extend(
                        detect_movements(
                            event,
                            competition,
                            rows,
                            state,
                        )
                    )

            LOG.info(
                "%s | Events: %d | Prematch: %d | Live: %d",
                competition["title"],
                len(events),
                prematch_count,
                live_count,
            )

        except RuntimeError as exc:

            LOG.error(
                "%s: %s",
                competition["title"],
                exc,
            )

            error_text = str(exc).lower()

            if (
                "credits" in error_text
                or "rate limit" in error_text
            ):
                LOG.error(
                    "Stopping scan to protect remaining API credits."
                )
                break

        except requests.RequestException as exc:

            LOG.error(
                "API request failed for %s: %s",
                competition["title"],
                exc,
            )

        except Exception:

            LOG.exception(
                "Unexpected error scanning %s",
                competition["title"],
            )

    # PREMATCH alerts first, then strongest movement.
    all_alerts.sort(
        key=lambda item: (
            item["status"] != "PREMATCH",
            -item["priority"],
        )
    )

    sent = 0
    now = utc_now()

    for alert in all_alerts:

        if sent >= MAX_ALERTS_PER_RUN:
            break

        selection_key = alert["selection_key"]

        previous_alert = state["alerts"].get(
            selection_key
        )

        previous_time = parse_time(previous_alert)

        if (
            previous_time
            and now - previous_time
            < timedelta(hours=ALERT_COOLDOWN_HOURS)
        ):
            continue

        try:

            telegram(alert["message"])

            state["alerts"][selection_key] = (
                now.isoformat()
            )

            sent += 1

            LOG.info(
                "Telegram alert sent: %d/%d",
                sent,
                MAX_ALERTS_PER_RUN,
            )

        except Exception:

            LOG.exception(
                "Telegram alert failed."
            )

    clean_state(state, now)
    save_state(state)

    LOG.info(
        "NEXUS FINISHED | Competitions scanned: %d/%d "
        "| Events: %d | Alerts sent: %d",
        successful_competitions,
        len(competitions),
        total_events,
        sent,
    )


if __name__ == "__main__":
    run()
