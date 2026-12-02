
import os
import json
import logging
import hashlib
from pathlib import Path
from datetime import datetime, timezone, timedelta
from collections import defaultdict

import requests

# =========================================================
# NEXUS SHARP ODDS MOVEMENT DETECTOR
# Football | 7 countries | Prematch + Live
# =========================================================

BASE = Path(__file__).parent
DATA = BASE / "data"
DATA.mkdir(exist_ok=True)
STATE_FILE = DATA / "state.json"

API_KEY = os.getenv("ODDS_API_KEY", "").strip()
BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()

REGIONS = os.getenv("ODDS_REGIONS", "eu,uk")
MARKETS = "h2h,spreads,totals"

MIN_DROP_PERCENT = 10.0
MIN_MOVING_BOOKMAKERS = 3
MAX_ALERTS_PER_RUN = 5
MAX_COMPARISON_AGE_MINUTES = 30
ALERT_COOLDOWN_HOURS = 6

BASE_URL = "https://api.the-odds-api.com/v4"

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
    format="%(asctime)s | %(levelname)s | %(message)s"
)
LOG = logging.getLogger("NEXUS")


# =========================================================
# STATE
# =========================================================

def load_state():
    try:
        state = json.loads(
            STATE_FILE.read_text(encoding="utf-8")
        )
    except Exception:
        state = {}

    state.setdefault("prices", {})
    state.setdefault("alerts", {})
    state.setdefault("competition_cursor", 0)

    return state


def save_state(state):
    STATE_FILE.write_text(
        json.dumps(state, indent=2, ensure_ascii=False),
        encoding="utf-8"
    )


def utc_now():
    return datetime.now(timezone.utc)


def parse_time(value):
    try:
        return datetime.fromisoformat(
            value.replace("Z", "+00:00")
        )
    except Exception:
        return None


# =========================================================
# API
# =========================================================

def api_get(path, params=None):
    if not API_KEY:
        raise RuntimeError("Missing ODDS_API_KEY.")

    params = dict(params or {})
    params["apiKey"] = API_KEY

    response = requests.get(
        BASE_URL + path,
        params=params,
        timeout=30
    )

    if response.status_code == 401:
        raise RuntimeError("Invalid Odds API key.")

    if response.status_code == 429:
        raise RuntimeError("Odds API rate limit reached.")

    response.raise_for_status()

    remaining = response.headers.get(
        "x-requests-remaining", "?"
    )
    used = response.headers.get(
        "x-requests-used", "?"
    )

    LOG.info(
        "API credits: remaining=%s used=%s",
        remaining,
        used
    )

    return response.json()


# =========================================================
# COUNTRY / COMPETITION FILTER
# =========================================================

def get_allowed_competitions():
    sports = api_get("/sports", {"all": "true"})

    allowed = []

    for sport in sports:
        key = str(sport.get("key", "")).lower()
        title = str(sport.get("title", "")).lower()

        if not key.startswith("soccer_"):
            continue

        if not sport.get("active", False):
            continue

        searchable = key + " " + title

        for country, aliases in COUNTRIES.items():
            if any(alias in searchable for alias in aliases):
                allowed.append({
                    "key": key,
                    "title": sport.get("title", key),
                    "country": country
                })
                break

    allowed.sort(
        key=lambda item: (
            item["country"],
            item["key"]
        )
    )

    LOG.info(
        "Allowed countries: %s",
        ", ".join(COUNTRIES.keys())
    )

    LOG.info(
        "Available allowed competitions: %d",
        len(allowed)
    )

    for item in allowed:
        LOG.info(
            "ALLOWED: %s | %s",
            item["country"],
            item["title"]
        )

    return allowed


def choose_competition(competitions, state):
    if not competitions:
        return None

    cursor = state["competition_cursor"] % len(competitions)
    selected = competitions[cursor]

    state["competition_cursor"] = (
        cursor + 1
    ) % len(competitions)

    return selected


# =========================================================
# TELEGRAM
# =========================================================

def telegram(message):
    if not BOT_TOKEN or not CHAT_ID:
        raise RuntimeError(
            "Missing Telegram GitHub Secrets."
        )

    url = (
        f"https://api.telegram.org/bot"
        f"{BOT_TOKEN}/sendMessage"
    )

    response = requests.post(
        url,
        json={
            "chat_id": CHAT_ID,
            "text": message,
            "disable_web_page_preview": True
        },
        timeout=30
    )

    response.raise_for_status()

    result = response.json()

    if not result.get("ok"):
        raise RuntimeError(
            f"Telegram rejected message: {result}"
        )


# =========================================================
# ODDS DATA
# =========================================================

def get_market_rows(event):
    rows = []

    for bookmaker in event.get("bookmakers", []):
        book_name = bookmaker.get(
            "title",
            bookmaker.get("key", "Unknown")
        )

        book_key = bookmaker.get("key", book_name)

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
                    "description": outcome.get(
                        "description", ""
                    ),
                    "price": float(price)
                })

    return rows


def make_price_key(event_id, row):
    return "|".join([
        str(event_id),
        str(row["market"]),
        str(row["point"]),
        str(row["name"]),
        str(row["description"]),
        str(row["book_key"])
    ])


def make_selection_key(event_id, row):
    return "|".join([
        str(event_id),
        str(row["market"]),
        str(row["point"]),
        str(row["name"]),
        str(row["description"])
    ])


# =========================================================
# MOVEMENT DETECTION
# =========================================================

def detect_movements(event, competition, rows, state):
    now = utc_now()
    event_id = str(event.get("id", ""))

    match = (
        f'{event.get("home_team", "?")} vs '
        f'{event.get("away_team", "?")}'
    )

    selections = defaultdict(list)

    for row in rows:
        selections[
            make_selection_key(event_id, row)
        ].append(row)

    alerts = []

    for selection_key, selection_rows in selections.items():
        movements = []

        for row in selection_rows:
            price_key = make_price_key(event_id, row)
            previous = state["prices"].get(price_key)

            # Save the current value for the next scan.
            old_price = None
            old_time = None

            if previous:
                old_price = previous.get("price")
                old_time = parse_time(
                    previous.get("timestamp", "")
                )

            if (
                old_price is not None
                and old_time is not None
                and old_price > 1
            ):
                age = now - old_time

                if timedelta(0) <= age <= timedelta(
                    minutes=MAX_COMPARISON_AGE_MINUTES
                ):
                    drop = (
                        (old_price - row["price"])
                        / old_price
                    ) * 100

                    if drop >= MIN_DROP_PERCENT:
                        movements.append({
                            "book": row["book"],
                            "old": old_price,
                            "new": row["price"],
                            "drop": drop
                        })

            state["prices"][price_key] = {
                "price": row["price"],
                "timestamp": now.isoformat()
            }

        # Require at least 3 different bookmakers.
        unique_books = {
            movement["book"]
            for movement in movements
        }

        if len(unique_books) < MIN_MOVING_BOOKMAKERS:
            continue

        movements.sort(
            key=lambda item: item["drop"],
            reverse=True
        )

        representative = selection_rows[0]

        movement_text = "\n".join(
            f'• {m["book"]}: '
            f'{m["old"]:.2f} → {m["new"]:.2f} '
            f'(-{m["drop"]:.1f}%)'
            for m in movements[:10]
        )

        strongest = movements[0]["drop"]

        message = (
            "🚨 NEXUS CONFIRMED ODDS MOVEMENT\n\n"
            f'Country: {competition["country"]}\n'
            f'Competition: {competition["title"]}\n'
            f'Match: {match}\n'
            f'Market: {representative["market"]}\n'
            f'Line: {representative["point"] '
            f'if representative["point"] is not None else "-"}\n'
            f'Selection: {representative["name"]}\n\n'
            f'Confirmed bookmakers: {len(unique_books)}\n'
            f'Strongest drop: {strongest:.1f}%\n\n'
            f'BOOKMAKER MOVEMENTS:\n{movement_text}\n\n'
            f'Checked: {now.strftime("%H:%M:%S UTC")}\n'
            '⚠️ Confirmed market movement, '
            'not a guaranteed betting opportunity.'
        )

        alerts.append({
            "selection_key": selection_key,
            "message": message,
            "priority": strongest
        })

    return alerts


# =========================================================
# MAIN
# =========================================================

def run():
    LOG.info("NEXUS SHARP MOVEMENT ENGINE STARTING")

    state = load_state()

    competitions = get_allowed_competitions()

    if not competitions:
        LOG.warning(
            "No supported active competitions found "
            "in the seven allowed countries."
        )
        save_state(state)
        return

    competition = choose_competition(
        competitions,
        state
    )

    LOG.info(
        "Selected competition: %s (%s)",
        competition["title"],
        competition["country"]
    )

    events = api_get(
        f'/sports/{competition["key"]}/odds',
        {
            "regions": REGIONS,
            "markets": MARKETS,
            "oddsFormat": "decimal",
            "dateFormat": "iso"
        }
    )

    LOG.info(
        "%s: %d events received",
        competition["title"],
        len(events)
    )

    all_alerts = []

    for event in events:
        rows = get_market_rows(event)

        if not rows:
            continue

        alerts = detect_movements(
            event,
            competition,
            rows,
            state
        )

        all_alerts.extend(alerts)

    all_alerts.sort(
        key=lambda item: item["priority"],
        reverse=True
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

        if previous_alert:
            previous_time = parse_time(previous_alert)

            if (
                previous_time
                and now - previous_time
                < timedelta(hours=ALERT_COOLDOWN_HOURS)
            ):
                continue

        telegram(alert["message"])

        state["alerts"][selection_key] = now.isoformat()

        sent += 1

    # Keep state file under control.
    cutoff = now - timedelta(days=7)

    cleaned_prices = {}

    for key, value in state["prices"].items():
        timestamp = parse_time(
            value.get("timestamp", "")
        )

        if timestamp and timestamp >= cutoff:
            cleaned_prices[key] = value

    state["prices"] = cleaned_prices

    if len(state["alerts"]) > 3000:
        state["alerts"] = dict(
            list(state["alerts"].items())[-2000:]
        )

    save_state(state)

    LOG.info(
        "NEXUS FINISHED | alerts sent: %d",
        sent
    )


if __name__ == "__main__":
    run()
