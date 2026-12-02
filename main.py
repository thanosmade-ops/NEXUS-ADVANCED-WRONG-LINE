
import os
import json
import time
import logging
from pathlib import Path
from datetime import datetime, timezone, timedelta

import requests

# =========================================================
# NEXUS ADVANCED WRONG LINE ENGINE
# =========================================================

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
DATA_DIR.mkdir(exist_ok=True)

STATE_FILE = DATA_DIR / "state.json"
HISTORY_FILE = DATA_DIR / "odds_history.json"

ODDS_API_KEY = os.getenv("ODDS_API_KEY", "").strip()
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()

ODDS_API_BASE = "https://api.the-odds-api.com/v4"

# Countries requested for NEXUS
COUNTRIES = {
    "CM": ["cameroon"],
    "UG": ["uganda"],
    "MX": ["mexico"],
    "IN": ["india"],
    "ID": ["indonesia"],
    "CO": ["colombia"],
    "PY": ["paraguay"],
}

# Detection rules
MIN_DROP_PERCENT = 10.0
MIN_CONFIRMING_BOOKMAKERS = 3
MAX_COMPARISON_MINUTES = 30
ALERT_COOLDOWN_HOURS = 6
MAX_ALERTS_PER_RUN = 5

# Odds API settings
REGIONS = "eu,uk"
MARKETS = "h2h,spreads,totals"
ODDS_FORMAT = "decimal"

MAX_HISTORY_SNAPSHOTS = 5000

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s",
)
LOG = logging.getLogger("NEXUS")

SESSION = requests.Session()


# =========================================================
# TIME / FILES
# =========================================================

def utc_now():
    return datetime.now(timezone.utc)


def parse_time(value):
    if not value:
        return None

    try:
        result = datetime.fromisoformat(
            value.replace("Z", "+00:00")
        )

        if result.tzinfo is None:
            result = result.replace(tzinfo=timezone.utc)

        return result.astimezone(timezone.utc)

    except (ValueError, TypeError):
        return None


def load_json(path, default):
    try:
        if path.exists():
            with path.open("r", encoding="utf-8") as file:
                result = json.load(file)

            return result

    except Exception:
        LOG.exception("Could not read %s", path)

    return default


def save_json(path, data):
    temporary = path.with_suffix(path.suffix + ".tmp")

    with temporary.open("w", encoding="utf-8") as file:
        json.dump(data, file, indent=2, ensure_ascii=False)

    temporary.replace(path)


def load_state():
    state = load_json(STATE_FILE, {})

    if not isinstance(state, dict):
        state = {}

    state.setdefault("prices", {})
    state.setdefault("alerts", {})
    state.setdefault("last_run", None)

    return state


# =========================================================
# ODDS API
# =========================================================

def api_get(path, params=None):
    if not ODDS_API_KEY:
        raise RuntimeError("ODDS_API_KEY is missing from GitHub Secrets")

    request_params = dict(params or {})
    request_params["apiKey"] = ODDS_API_KEY

    url = f"{ODDS_API_BASE}{path}"

    response = SESSION.get(
        url,
        params=request_params,
        timeout=30,
    )

    remaining = response.headers.get("x-requests-remaining")
    used = response.headers.get("x-requests-used")

    if remaining is not None or used is not None:
        LOG.info(
            "API credits: remaining=%s | used=%s",
            remaining,
            used,
        )

    response.raise_for_status()
    return response.json()


def country_for_sport(sport_key):
    key = str(sport_key).lower()

    for country_code, aliases in COUNTRIES.items():
        for alias in aliases:
            if alias in key:
                return country_code

    return None


def get_allowed_competitions():
    sports = api_get(
        "/sports/",
        {"all": "true"},
    )

    competitions = []

    for sport in sports:
        sport_key = sport.get("key", "")

        if not sport_key.startswith("soccer_"):
            continue

        country_code = country_for_sport(sport_key)

        if country_code not in COUNTRIES:
            continue

        competitions.append({
            "key": sport_key,
            "title": sport.get("title", sport_key),
            "country": country_code,
        })

    competitions.sort(
        key=lambda item: (
            item["country"],
            item["title"].lower(),
        )
    )

    return competitions


def get_competition_odds(competition):
    endpoint = f"/sports/{competition['key']}/odds/"

    return api_get(
        endpoint,
        {
            "regions": REGIONS,
            "markets": MARKETS,
            "oddsFormat": ODDS_FORMAT,
            "dateFormat": "iso",
        },
    )


# =========================================================
# EVENT STATUS / MARKET DATA
# =========================================================

def get_event_status(event):
    commence = parse_time(event.get("commence_time"))

    if commence and commence <= utc_now():
        return "LIVE"

    return "PREMATCH"


def get_market_rows(event):
    rows = []

    for bookmaker in event.get("bookmakers", []):
        book_key = bookmaker.get("key", "")
        book_title = bookmaker.get("title", book_key)

        for market in bookmaker.get("markets", []):
            market_key = market.get("key", "")

            for outcome in market.get("outcomes", []):
                try:
                    price = float(outcome.get("price", 0))
                except (TypeError, ValueError):
                    continue

                if price <= 1.0:
                    continue

                rows.append({
                    "book": book_title,
                    "book_key": book_key,
                    "market": market_key,
                    "selection": str(outcome.get("name", "")),
                    "point": outcome.get("point"),
                    "price": price,
                })

    return rows


def event_name(event):
    home = event.get("home_team", "Unknown")
    away = event.get("away_team", "Unknown")
    return f"{home} vs {away}"


def price_key(event, row):
    return "|".join([
        str(event.get("id", "")),
        str(row["book_key"]),
        str(row["market"]),
        str(row["point"]),
        str(row["selection"]),
    ])


def selection_key(event, row):
    return "|".join([
        str(event.get("id", "")),
        str(row["market"]),
        str(row["point"]),
        str(row["selection"]),
    ])


# =========================================================
# WEBSITE ODDS HISTORY
# =========================================================

def save_odds_snapshot(event, competition, rows, history):
    snapshot = {
        "timestamp": utc_now().isoformat(),
        "event_id": str(event.get("id", "")),
        "home": event.get("home_team", "Unknown"),
        "away": event.get("away_team", "Unknown"),
        "competition": competition["title"],
        "country": competition["country"],
        "status": get_event_status(event),
        "commence_time": event.get("commence_time"),
        "prices": [
            {
                "book": row["book"],
                "book_key": row["book_key"],
                "market": row["market"],
                "selection": row["selection"],
                "point": row["point"],
                "price": row["price"],
            }
            for row in rows
        ],
    }

    history.append(snapshot)

    if len(history) > MAX_HISTORY_SNAPSHOTS:
        del history[:-MAX_HISTORY_SNAPSHOTS]


# =========================================================
# WRONG LINE DETECTION
# =========================================================

def detect_movements(event, competition, rows, state):
    now = utc_now()
    dropped = {}

    for row in rows:
        key = price_key(event, row)
        old = state["prices"].get(key)

        current_price = row["price"]

        if old:
            old_price = float(old.get("price", 0))
            old_time = parse_time(old.get("timestamp"))

            if old_price > 0 and old_time:
                age_minutes = (
                    now - old_time
                ).total_seconds() / 60

                if 0 <= age_minutes <= MAX_COMPARISON_MINUTES:
                    drop_percent = (
                        (old_price - current_price) / old_price
                    ) * 100

                    if drop_percent >= MIN_DROP_PERCENT:
                        group = selection_key(event, row)

                        dropped.setdefault(group, []).append({
                            "book": row["book"],
                            "book_key": row["book_key"],
                            "market": row["market"],
                            "selection": row["selection"],
                            "point": row["point"],
                            "old_price": old_price,
                            "new_price": current_price,
                            "drop_percent": drop_percent,
                        })

        state["prices"][key] = {
            "price": current_price,
            "timestamp": now.isoformat(),
        }

    alerts = []

    for group, movements in dropped.items():
        unique_books = {
            movement["book_key"]
            for movement in movements
        }

        if len(unique_books) < MIN_CONFIRMING_BOOKMAKERS:
            continue

        alert_key = group
        last_alert = parse_time(
            state["alerts"].get(alert_key)
        )

        if last_alert:
            hours_since = (
                now - last_alert
            ).total_seconds() / 3600

            if hours_since < ALERT_COOLDOWN_HOURS:
                continue

        movements.sort(
            key=lambda item: item["drop_percent"],
            reverse=True,
        )

        alerts.append({
            "event": event,
            "competition": competition,
            "movements": movements,
            "alert_key": alert_key,
        })

    return alerts


# =========================================================
# TELEGRAM
# =========================================================

def send_telegram(message):
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        LOG.error("Telegram configuration is missing")
        return False

    url = (
        f"https://api.telegram.org/"
        f"bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    )

    try:
        response = SESSION.post(
            url,
            json={
                "chat_id": TELEGRAM_CHAT_ID,
                "text": message,
                "disable_web_page_preview": True,
            },
            timeout=20,
        )

        response.raise_for_status()

        result = response.json()

        if not result.get("ok"):
            LOG.error("Telegram returned an unsuccessful response")
            return False

        return True

    except Exception:
        LOG.exception("Telegram message failed")
        return False


def format_alert(alert):
    event = alert["event"]
    competition = alert["competition"]
    movements = alert["movements"]

    strongest = movements[0]

    market = strongest["market"].upper()
    selection = strongest["selection"]

    if strongest["point"] is not None:
        selection += f" {strongest['point']}"

    lines = [
        "🚨 NEXUS WRONG LINE DETECTED",
        "",
        f"🌍 Country: {competition['country']}",
        f"🏆 League: {competition['title']}",
        f"⚽ Match: {event_name(event)}",
        f"📊 Status: {get_event_status(event)}",
        f"🎯 Market: {market}",
        f"📌 Selection: {selection}",
        "",
        "📉 CONFIRMED ODDS MOVEMENT",
        "",
    ]

    for movement in movements:
        lines.append(
            f"{movement['book']}: "
            f"{movement['old_price']:.2f} → "
            f"{movement['new_price']:.2f} "
            f"(-{movement['drop_percent']:.1f}%)"
        )

    lines.extend([
        "",
        f"✅ Confirming bookmakers: "
        f"{len({m['book_key'] for m in movements})}",
        "",
        "NEXUS MARKET FLOW",
    ])

    return "\n".join(lines)


# =========================================================
# CLEAN OLD STATE
# =========================================================

def clean_state(state):
    now = utc_now()
    cutoff = now - timedelta(days=2)

    cleaned_prices = {}

    for key, value in state["prices"].items():
        timestamp = parse_time(value.get("timestamp"))

        if timestamp and timestamp >= cutoff:
            cleaned_prices[key] = value

    state["prices"] = cleaned_prices

    cleaned_alerts = {}

    for key, value in state["alerts"].items():
        timestamp = parse_time(value)

        if timestamp and timestamp >= cutoff:
            cleaned_alerts[key] = value

    state["alerts"] = cleaned_alerts


# =========================================================
# MAIN SCANNER
# =========================================================

def run():
    LOG.info("NEXUS SHARP MOVEMENT ENGINE STARTING")
    LOG.info(
        "Rules: drop >= %.1f%% | confirmation >= %s bookmakers | "
        "comparison <= %s minutes",
        MIN_DROP_PERCENT,
        MIN_CONFIRMING_BOOKMAKERS,
        MAX_COMPARISON_MINUTES,
    )

    if not ODDS_API_KEY:
        raise RuntimeError("ODDS_API_KEY missing from environment")

    state = load_state()
    history = load_json(HISTORY_FILE, [])

    if not isinstance(history, list):
        history = []

    competitions = get_allowed_competitions()

    LOG.info(
        "Allowed countries: %s",
        ", ".join(COUNTRIES.keys()),
    )
    LOG.info(
        "All available allowed competitions found: %s",
        len(competitions),
    )

    for competition in competitions:
        LOG.info(
            "AVAILABLE: %s | %s | %s",
            competition["country"],
            competition["title"],
            competition["key"],
        )

    all_alerts = []
    total_events = 0
    prematch_events = 0
    live_events = 0
    scanned_competitions = 0

    for index, competition in enumerate(competitions, start=1):
        LOG.info(
            "Scanning competition %s/%s: %s (%s)",
            index,
            len(competitions),
            competition["title"],
            competition["country"],
        )

        try:
            events = get_competition_odds(competition)
            scanned_competitions += 1

            LOG.info(
                "%s: %s events received",
                competition["key"],
                len(events),
            )

            for event in events:
                total_events += 1

                status = get_event_status(event)

                if status == "LIVE":
                    live_events += 1
                else:
                    prematch_events += 1

                rows = get_market_rows(event)

                if not rows:
                    continue

                # Save every available odds snapshot for the website.
                save_odds_snapshot(
                    event,
                    competition,
                    rows,
                    history,
                )

                # Check for confirmed bookmaker movements.
                event_alerts = detect_movements(
                    event,
                    competition,
                    rows,
                    state,
                )

                all_alerts.extend(event_alerts)

        except requests.HTTPError as error:
            LOG.error(
                "API error for %s: %s",
                competition["title"],
                error,
            )

        except Exception:
            LOG.exception(
                "Error scanning %s",
                competition["title"],
            )

    sent = 0

    for alert in all_alerts:
        if sent >= MAX_ALERTS_PER_RUN:
            break

        message = format_alert(alert)

        if send_telegram(message):
            state["alerts"][alert["alert_key"]] = (
                utc_now().isoformat()
            )
            sent += 1
            LOG.info(
                "Alert sent: %s",
                event_name(alert["event"]),
            )

    state["last_run"] = utc_now().isoformat()

    clean_state(state)

    save_json(STATE_FILE, state)
    save_json(HISTORY_FILE, history)

    LOG.info("----------------------------------------")
    LOG.info(
        "NEXUS FINISHED | competitions scanned: %s/%s",
        scanned_competitions,
        len(competitions),
    )
    LOG.info("Events received: %s", total_events)
    LOG.info("Prematch events: %s", prematch_events)
    LOG.info("Live events: %s", live_events)
    LOG.info("Website history snapshots: %s", len(history))
    LOG.info("Alerts sent: %s", sent)
    LOG.info("----------------------------------------")


if __name__ == "__main__":
    run()
