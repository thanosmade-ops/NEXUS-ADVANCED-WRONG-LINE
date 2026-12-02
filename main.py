
import os
import json
import time
import logging
import hashlib
from pathlib import Path
from datetime import datetime, timezone, timedelta
from collections import defaultdict

import requests

# ============================================================
# NEXUS ADVANCED WRONG LINE ENGINE
# Football odds movement scanner
# ============================================================

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
DATA_DIR.mkdir(exist_ok=True)
STATE_FILE = DATA_DIR / "state.json"

API_KEY = os.getenv("ODDS_API_KEY", "").strip()
TELEGRAM_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()

BASE_URL = "https://api.the-odds-api.com/v4"
REGIONS = os.getenv("ODDS_REGIONS", "eu,uk")
REQUEST_TIMEOUT = 25

# Only these countries are allowed.
COUNTRIES = {
    "cameroon": ["cameroon"],
    "uganda": ["uganda"],
    "mexico": ["mexico", "liga mx"],
    "india": ["india"],
    "indonesia": ["indonesia"],
    "colombia": ["colombia"],
    "paraguay": ["paraguay"],
}

# Movement requirements
MIN_DROP_PERCENT = 10.0
MIN_CONFIRMING_BOOKMAKERS = 3
MAX_SNAPSHOT_AGE_MINUTES = 30
ALERT_COOLDOWN_HOURS = 6

# One competition per run to reduce API usage.
MAX_COMPETITIONS_PER_RUN = 1

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s"
)
log = logging.getLogger("NEXUS")


# ============================================================
# STATE
# ============================================================

def load_state():
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as file:
            state = json.load(file)
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        state = {}

    state.setdefault("snapshots", {})
    state.setdefault("sent", {})
    state.setdefault("competition_cursor", 0)

    return state


def save_state(state):
    DATA_DIR.mkdir(exist_ok=True)
    temporary_file = STATE_FILE.with_suffix(".tmp")

    with open(temporary_file, "w", encoding="utf-8") as file:
        json.dump(state, file, ensure_ascii=False, indent=2)

    temporary_file.replace(STATE_FILE)


# ============================================================
# API
# ============================================================

def api_get(path, params=None):
    if not API_KEY:
        raise RuntimeError(
            "ODDS_API_KEY is missing from GitHub Secrets."
        )

    request_params = dict(params or {})
    request_params["apiKey"] = API_KEY

    response = requests.get(
        BASE_URL + path,
        params=request_params,
        timeout=REQUEST_TIMEOUT
    )

    if response.status_code == 401:
        raise RuntimeError("The Odds API key is invalid (401).")

    if response.status_code == 429:
        raise RuntimeError("The Odds API quota/rate limit was reached (429).")

    response.raise_for_status()

    remaining = response.headers.get("x-requests-remaining", "?")
    used = response.headers.get("x-requests-used", "?")

    log.info(
        "API credits: remaining=%s | used=%s",
        remaining,
        used
    )

    return response.json()


def get_allowed_competitions():
    sports = api_get("/sports", {"all": "true"})

    allowed = []

    for sport in sports:
        if not sport.get("active", True):
            continue

        key = str(sport.get("key", "")).lower()
        title = str(sport.get("title", "")).lower()
        search_text = key + " " + title

        if not key.startswith("soccer_"):
            continue

        for country, aliases in COUNTRIES.items():
            if any(alias in search_text for alias in aliases):
                allowed.append({
                    "key": key,
                    "title": sport.get("title", key),
                    "country": country.title()
                })
                break

    # Remove duplicate competition keys.
    unique = {}
    for competition in allowed:
        unique[competition["key"]] = competition

    return list(unique.values())


# ============================================================
# TELEGRAM
# ============================================================

def send_telegram(message):
    if not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID:
        raise RuntimeError(
            "TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID is missing."
        )

    url = (
        "https://api.telegram.org/bot"
        + TELEGRAM_TOKEN
        + "/sendMessage"
    )

    response = requests.post(
        url,
        json={
            "chat_id": TELEGRAM_CHAT_ID,
            "text": message,
            "disable_web_page_preview": True
        },
        timeout=REQUEST_TIMEOUT
    )

    response.raise_for_status()

    result = response.json()
    if not result.get("ok"):
        raise RuntimeError("Telegram did not confirm message delivery.")


# ============================================================
# ODDS DATA
# ============================================================

def get_event_rows(event):
    rows = []

    for bookmaker in event.get("bookmakers", []):
        bookmaker_key = bookmaker.get("key", "")
        bookmaker_name = bookmaker.get("title", bookmaker_key)

        for market in bookmaker.get("markets", []):
            market_key = market.get("key", "")
            point = market.get("point")

            for outcome in market.get("outcomes", []):
                price = outcome.get("price")

                if not isinstance(price, (int, float)):
                    continue

                if price <= 1:
                    continue

                rows.append({
                    "book_key": bookmaker_key,
                    "book_name": bookmaker_name,
                    "market": market_key,
                    "point": point,
                    "selection": outcome.get("name", ""),
                    "description": outcome.get("description", ""),
                    "price": float(price)
                })

    return rows


def selection_key(row):
    return "|".join([
        str(row["book_key"]),
        str(row["market"]),
        str(row["point"]),
        str(row["selection"]),
        str(row["description"])
    ])


def group_key(row):
    return "|".join([
        str(row["market"]),
        str(row["point"]),
        str(row["selection"]),
        str(row["description"])
    ])


# ============================================================
# MOVEMENT DETECTION
# ============================================================

def detect_confirmed_drops(event, competition, rows, state):
    alerts = []

    event_id = str(event.get("id", ""))
    if not event_id:
        return alerts

    now = datetime.now(timezone.utc)
    old_snapshot = state["snapshots"].get(event_id, {})

    old_updated = old_snapshot.get("updated")
    old_prices = old_snapshot.get("prices", {})

    previous_time = None

    if old_updated:
        try:
            previous_time = datetime.fromisoformat(
                old_updated.replace("Z", "+00:00")
            )
        except ValueError:
            previous_time = None

    snapshot_is_recent = (
        previous_time is not None
        and now - previous_time
        <= timedelta(minutes=MAX_SNAPSHOT_AGE_MINUTES)
    )

    current_prices = {}

    for row in rows:
        current_prices[selection_key(row)] = row["price"]

    # Group current odds by exact market, line and selection.
    groups = defaultdict(list)

    for row in rows:
        groups[group_key(row)].append(row)

    for exact_key, group in groups.items():
        if not snapshot_is_recent:
            continue

        movers = []
        used_books = set()

        for row in group:
            book_key = row["book_key"]

            if book_key in used_books:
                continue

            previous_price = old_prices.get(selection_key(row))

            if not isinstance(previous_price, (int, float)):
                continue

            if previous_price <= 1:
                continue

            current_price = row["price"]

            # Only detect odds drops.
            drop_percent = (
                (previous_price - current_price)
                / previous_price
            ) * 100

            if drop_percent >= MIN_DROP_PERCENT:
                movers.append({
                    "book": row["book_name"],
                    "before": previous_price,
                    "after": current_price,
                    "drop": drop_percent
                })
                used_books.add(book_key)

        if len(movers) < MIN_CONFIRMING_BOOKMAKERS:
            continue

        # Stable cooldown key for this exact event/market/selection.
        cooldown_key = hashlib.sha256(
            (event_id + "|" + exact_key).encode("utf-8")
        ).hexdigest()

        last_sent = state["sent"].get(cooldown_key)

        if last_sent:
            try:
                last_sent_time = datetime.fromisoformat(
                    last_sent.replace("Z", "+00:00")
                )

                if now - last_sent_time < timedelta(
                    hours=ALERT_COOLDOWN_HOURS
                ):
                    continue
            except ValueError:
                pass

        movers.sort(key=lambda item: item["drop"], reverse=True)

        first = group[0]
        home = event.get("home_team", "Unknown")
        away = event.get("away_team", "Unknown")
        score = event.get("scores")

        score_text = "N/A"

        if isinstance(score, list) and score:
            score_parts = []

            for item in score:
                if isinstance(item, dict):
                    score_parts.append(
                        str(item.get("score", "?"))
                    )

            if score_parts:
                score_text = " - ".join(score_parts)

        line = (
            str(first["point"])
            if first["point"] is not None
            else "-"
        )

        message_lines = [
            "🚨 NEXUS CONFIRMED WRONG LINE",
            "",
            "Country: " + competition["country"],
            "League: " + competition["title"],
            "Match: " + home + " vs " + away,
            "Score: " + score_text,
            "",
            "Market: " + first["market"],
            "Line: " + line,
            "Selection: " + first["selection"],
            "",
            "📉 CONFIRMED ODDS DROPS"
        ]

        if first["description"]:
            message_lines.append(
                "Description: " + str(first["description"])
            )

        for mover in movers:
            message_lines.append(
                "{}: {:.2f} → {:.2f} (-{:.1f}%)".format(
                    mover["book"],
                    mover["before"],
                    mover["after"],
                    mover["drop"]
                )
            )

        message_lines.extend([
            "",
            "Confirming bookmakers: " + str(len(movers)),
            "⚠️ Check the current odds before placing a bet."
        ])

        alerts.append({
            "key": cooldown_key,
            "message": "\n".join(message_lines)
        })

    # Save the latest prices after checking the previous snapshot.
    state["snapshots"][event_id] = {
        "updated": now.isoformat(),
        "prices": current_prices
    }

    return alerts


# ============================================================
# MAIN SCANNER
# ============================================================

def run():
    if not API_KEY:
        raise RuntimeError("ODDS_API_KEY is missing.")

    if not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID:
        raise RuntimeError("Telegram secrets are missing.")

    state = load_state()

    competitions = get_allowed_competitions()

    if not competitions:
        log.warning(
            "No active competitions found for the 7 allowed countries."
        )
        save_state(state)
        return

    log.info(
        "Allowed competitions found: %d",
        len(competitions)
    )

    cursor = int(state.get("competition_cursor", 0))
    cursor = cursor % len(competitions)

    selected = []

    for offset in range(
        min(MAX_COMPETITIONS_PER_RUN, len(competitions))
    ):
        index = (cursor + offset) % len(competitions)
        selected.append(competitions[index])

    state["competition_cursor"] = (
        cursor + len(selected)
    ) % len(competitions)

    alerts_sent = 0

    for competition in selected:
        sport_key = competition["key"]

        log.info(
            "Scanning %s (%s)",
            competition["title"],
            competition["country"]
        )

        try:
            events = api_get(
                "/sports/" + sport_key + "/odds",
                {
                    "regions": REGIONS,
                    "markets": "h2h,spreads,totals",
                    "oddsFormat": "decimal",
                    "dateFormat": "iso"
                }
            )

        except Exception as error:
            log.error(
                "Could not scan %s: %s",
                sport_key,
                error
            )
            continue

        log.info(
            "%s: %d events received",
            sport_key,
            len(events)
        )

        for event in events:
            rows = get_event_rows(event)

            if not rows:
                continue

            alerts = detect_confirmed_drops(
                event,
                competition,
                rows,
                state
            )

            for alert in alerts:
                try:
                    send_telegram(alert["message"])

                    state["sent"][alert["key"]] = (
                        datetime.now(timezone.utc).isoformat()
                    )

                    alerts_sent += 1

                    log.info(
                        "Confirmed movement alert sent: %s",
                        event.get("id", "")
                    )

                except Exception as error:
                    log.error(
                        "Telegram delivery failed: %s",
                        error
                    )

    # Keep state files from growing indefinitely.
    if len(state["sent"]) > 5000:
        state["sent"] = dict(
            list(state["sent"].items())[-3000:]
        )

    if len(state["snapshots"]) > 5000:
        state["snapshots"] = dict(
            list(state["snapshots"].items())[-3000:]
        )

    save_state(state)

    log.info(
        "NEXUS finished. Alerts sent: %d",
        alerts_sent
    )


if __name__ == "__main__":
    run()
