
import os
import json
import logging
from pathlib import Path
from datetime import datetime, timezone, timedelta
from collections import defaultdict

import requests

# =========================================================
# NEXUS ADVANCED WRONG LINE ENGINE
# Football | All available competitions in 7 countries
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
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None


def load_state():
    try:
        state = json.loads(STATE_FILE.read_text(encoding="utf-8"))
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


def api_get(path, params=None):
    if not API_KEY:
        raise RuntimeError("Missing ODDS_API_KEY GitHub Secret.")

    query = dict(params or {})
    query["apiKey"] = API_KEY

    response = requests.get(
        BASE_URL + path,
        params=query,
        timeout=REQUEST_TIMEOUT,
    )

    if response.status_code == 401:
        raise RuntimeError("Invalid Odds API key (HTTP 401).")

    if response.status_code == 429:
        raise RuntimeError("Odds API rate limit / credits reached (HTTP 429).")

    response.raise_for_status()

    LOG.info(
        "API credits: remaining=%s | used=%s",
        response.headers.get("x-requests-remaining", "?"),
        response.headers.get("x-requests-used", "?"),
    )

    return response.json()


# =========================================================
# FIND ALL AVAILABLE COMPETITIONS
# =========================================================

def get_allowed_competitions():
    sports = api_get("/sports", {"all": "true"})

    if not isinstance(sports, list):
        raise RuntimeError("Odds API /sports response was not a list.")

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

        if not sport.get("active", False):
            continue

        for country, aliases in COUNTRIES.items():
            if any(alias in searchable for alias in aliases):
                if key not in seen:
                    allowed.append({
                        "key": key,
                        "title": title,
                        "country": country,
                    })
                    seen.add(key)
                break

    allowed.sort(
        key=lambda item: (
            item["country"],
            item["title"].lower()
        )
    )

    LOG.info("Allowed countries: %s", ", ".join(COUNTRIES.keys()))
    LOG.info(
        "All available allowed competitions found: %d",
        len(allowed)
    )

    for item in allowed:
        LOG.info(
            "AVAILABLE: %s | %s | %s",
            item["country"],
            item["title"],
            item["key"]
        )

    return allowed


# =========================================================
# TELEGRAM
# =========================================================

def telegram(message):
    if not BOT_TOKEN or not CHAT_ID:
        raise RuntimeError(
            "Missing TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID GitHub Secret."
        )

    url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage"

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
        raise RuntimeError(f"Telegram rejected message: {result}")


# =========================================================
# ODDS DATA
# =========================================================

def get_market_rows(event):
    rows = []

    for bookmaker in event.get("bookmakers", []):
        book_name = (
            bookmaker.get("title")
            or bookmaker.get("key", "Unknown")
        )

        book_key = bookmaker.get("key") or book_name

        for market in bookmaker.get("markets", []):
            market_key = market.get("key", "")

            for outcome in market.get("outcomes", []):
                price = outcome.get("price")

                if not isinstance(price, (int, float)) or price <= 1:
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

            old_price = previous.get("price") if previous else None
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
                            "book_key": row["book_key"],
                            "old": old_price,
                            "new": row["price"],
                            "drop": drop,
                        })

            # Save current price for next comparison.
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
            reverse=True
        )

        representative = selection_rows[0]

        line_value = representative["point"]
        line_text = (
            str(line_value)
            if line_value is not None
            else "-"
        )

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
            f"Match: {match}\n"
            f'Market: {representative["market"]}\n'
            f"Line: {line_text}\n"
            f'Selection: {representative["name"]}\n\n'
            f"Confirmed bookmakers: {len(unique_books)}\n"
            f"Strongest drop: {strongest:.1f}%\n\n"
            f"BOOKMAKER MOVEMENTS:\n{movement_text}\n\n"
            f'Checked: {now.strftime("%H:%M:%S UTC")}\n'
            "⚠️ Confirmed market movement, "
            "not a guaranteed betting opportunity."
        )

        alerts.append({
            "selection_key": selection_key,
            "message": message,
            "priority": strongest,
        })

    return alerts


# =========================================================
# CLEAN OLD STATE
# =========================================================

def clean_state(state, now):
    cutoff = now - timedelta(days=7)

    state["prices"] = {
        key: value
        for key, value in state["prices"].items()
        if parse_time(value.get("timestamp"))
        and parse_time(value.get("timestamp")) >= cutoff
    }

    if len(state["alerts"]) > 3000:
        state["alerts"] = dict(
            list(state["alerts"].items())[-2000:]
        )


# =========================================================
# MAIN - SCAN EVERY COMPETITION
# =========================================================

def run():
    LOG.info("NEXUS SHARP MOVEMENT ENGINE STARTING")
    LOG.info(
        "Mode: ALL available competitions in all 7 allowed countries"
    )

    LOG.info(
        "Rules: drop >= %.1f%% | confirmation >= %d bookmakers | comparison <= %d minutes",
        MIN_DROP_PERCENT,
        MIN_MOVING_BOOKMAKERS,
        MAX_COMPARISON_AGE_MINUTES,
    )

    state = load_state()
    competitions = get_allowed_competitions()

    if not competitions:
        LOG.warning(
            "No active supported competitions found "
            "in the seven allowed countries."
        )
        save_state(state)
        return

    all_alerts = []
    total_events = 0
    successful_competitions = 0

    for index, competition in enumerate(
        competitions,
        start=1
    ):
        LOG.info(
            "Scanning competition %d/%d: %s (%s)",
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
                    "%s returned an unexpected odds response; skipping.",
                    competition["title"]
                )
                continue

            successful_competitions += 1
            total_events += len(events)

            LOG.info(
                "%s: %d events received",
                competition["key"],
                len(events)
            )

            for event in events:
                rows = get_market_rows(event)

                if rows:
                    all_alerts.extend(
                        detect_movements(
                            event,
                            competition,
                            rows,
                            state
                        )
                    )

        except RuntimeError as exc:
            LOG.error(
                "%s: %s",
                competition["title"],
                exc
            )

            if (
                "rate limit" in str(exc).lower()
                or "credits" in str(exc).lower()
            ):
                LOG.error(
                    "Stopping remaining competitions "
                    "to avoid repeated API calls after quota limit."
                )
                break

        except requests.RequestException as exc:
            LOG.error(
                "Request failed for %s: %s",
                competition["title"],
                exc
            )

        except Exception:
            LOG.exception(
                "Unexpected error while scanning %s",
                competition["title"]
            )

    # Sort alerts by strongest movement.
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

        previous_time = (
            parse_time(previous_alert)
            if previous_alert else None
        )

        if (
            previous_time
            and now - previous_time
            < timedelta(hours=ALERT_COOLDOWN_HOURS)
        ):
            continue

        try:
            telegram(alert["message"])

            state["alerts"][selection_key] = now.isoformat()
            sent += 1

            LOG.info(
                "Telegram alert sent (%d/%d)",
                sent,
                MAX_ALERTS_PER_RUN
            )

        except Exception:
            LOG.exception("Failed to send Telegram alert")

    clean_state(state, now)
    save_state(state)

    LOG.info(
        "NEXUS FINISHED | competitions scanned: %d/%d | events received: %d | alerts sent: %d",
        successful_competitions,
        len(competitions),
        total_events,
        sent,
    )


if __name__ == "__main__":
    run()
