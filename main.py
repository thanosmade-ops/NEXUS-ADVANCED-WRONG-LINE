
import os
import re
import json
import logging
from pathlib import Path
from datetime import datetime, timezone, timedelta
from collections import defaultdict

import requests

# =========================================================
# NEXUS ADVANCED WRONG LINE ENGINE
# FOOTBALL | H2H + TOTALS + SPREADS
# =========================================================

BASE = Path(__file__).resolve().parent
DATA_DIR = BASE / "data"
DATA_DIR.mkdir(exist_ok=True)

STATE_FILE = DATA_DIR / "state.json"
HISTORY_FILE = DATA_DIR / "odds_history.json"

API_KEY = os.getenv("ODDS_API_KEY", "").strip()
BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()

BASE_URL = "https://api.the-odds-api.com/v4"

REGIONS = "eu"
MARKETS = "h2h,totals,spreads"

MIN_DROP_PERCENT = 10.0
MIN_MOVING_BOOKMAKERS = 3

MAX_ALERTS_PER_RUN = 5
MAX_COMPARISON_AGE_HOURS = 6
ALERT_COOLDOWN_HOURS = 6

MAX_HISTORY_SNAPSHOTS = 4000
PRICE_BASELINE_DAYS = 7

# API BUDGET
MAX_CREDITS_PER_RUN = 12
EXPECTED_CREDITS_PER_COMPETITION = 3

# ONLY ALLOWED COUNTRIES
COUNTRIES = {
    "BR": ["brazil", "brasil"],
    "MN": ["mongolia"],
    "IN": ["india"],
    "CO": ["colombia"],
    "EG": ["egypt"],
    "EC": ["ecuador"],
    "JP": ["japan"],
    "PY": ["paraguay"],
    "GR": ["greece"],
    "UY": ["uruguay"],
}

COUNTRY_NAMES = {
    "BR": "Brazil",
    "MN": "Mongolia",
    "IN": "India",
    "CO": "Colombia",
    "EG": "Egypt",
    "EC": "Ecuador",
    "JP": "Japan",
    "PY": "Paraguay",
    "GR": "Greece",
    "UY": "Uruguay",
}

MARKET_NAMES = {
    "h2h": "FULL TIME 1X2",
    "totals": "OVER / UNDER",
    "spreads": "ASIAN HANDICAP",
}

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s",
)

LOG = logging.getLogger("NEXUS")
SESSION = requests.Session()


# =========================================================
# TIME AND JSON
# =========================================================

def utc_now():
    return datetime.now(timezone.utc)


def parse_time(value):
    try:
        if not value:
            return None

        result = datetime.fromisoformat(
            str(value).replace("Z", "+00:00")
        )

        if result.tzinfo is None:
            result = result.replace(tzinfo=timezone.utc)

        return result.astimezone(timezone.utc)

    except (ValueError, TypeError):
        return None


def load_json(path, default):
    try:
        with path.open("r", encoding="utf-8") as file:
            return json.load(file)

    except (OSError, ValueError, TypeError):
        return default


def save_json(path, value):
    temporary = path.with_suffix(path.suffix + ".tmp")

    with temporary.open("w", encoding="utf-8") as file:
        json.dump(
            value,
            file,
            ensure_ascii=False,
            indent=2,
        )

    temporary.replace(path)


def load_state():
    state = load_json(STATE_FILE, {})

    if not isinstance(state, dict):
        state = {}

    state.setdefault("prices", {})
    state.setdefault("alerts", {})
    state.setdefault("competition_cursor", 0)

    if not isinstance(state["prices"], dict):
        state["prices"] = {}

    if not isinstance(state["alerts"], dict):
        state["alerts"] = {}

    return state


def load_history():
    history = load_json(HISTORY_FILE, [])

    return history if isinstance(history, list) else []


# =========================================================
# ODDS API
# =========================================================

def api_get(path, params=None, allow_unsupported=False):

    if not API_KEY:
        raise RuntimeError(
            "Missing ODDS_API_KEY GitHub Secret."
        )

    query = dict(params or {})
    query["apiKey"] = API_KEY

    response = SESSION.get(
        BASE_URL + path,
        params=query,
        timeout=40,
    )

    remaining = response.headers.get(
        "x-requests-remaining", "?"
    )

    used = response.headers.get(
        "x-requests-used", "?"
    )

    last = response.headers.get(
        "x-requests-last", "?"
    )

    LOG.info(
        "API credits: remaining=%s | used=%s | last=%s",
        remaining,
        used,
        last,
    )

    if response.status_code == 401:
        raise RuntimeError("Invalid Odds API key.")

    if response.status_code == 429:
        raise RuntimeError("Odds API rate limit reached.")

    if allow_unsupported and response.status_code in (404, 422):
        LOG.warning(
            "Competition unavailable: %s | HTTP %s",
            path,
            response.status_code,
        )
        return []

    response.raise_for_status()

    try:
        return response.json()

    except ValueError as exc:
        raise RuntimeError(
            "Odds API returned invalid JSON."
        ) from exc


# =========================================================
# COMPETITION DISCOVERY
# =========================================================

def normalize_text(value):

    value = str(value or "").lower()

    value = value.replace("_", " ")
    value = value.replace("-", " ")

    value = re.sub(
        r"[^a-z0-9 ]+",
        " ",
        value,
    )

    return " ".join(value.split())


def identify_country(sport):

    searchable = normalize_text(" ".join([
        str(sport.get("key", "")),
        str(sport.get("title", "")),
        str(sport.get("group", "")),
        str(sport.get("description", "")),
    ]))

    words = set(searchable.split())

    for country, aliases in COUNTRIES.items():

        for alias in aliases:

            normalized_alias = normalize_text(alias)

            if normalized_alias in words:
                return country

    return None


def get_allowed_competitions():

    LOG.info("Downloading football competitions catalog...")

    sports = api_get(
        "/sports",
        {"all": "true"},
    )

    if not isinstance(sports, list):

        LOG.warning(
            "Sports catalog returned unexpected data."
        )

        return []

    matching = []
    active = []
    seen = set()

    for sport in sports:

        key = str(
            sport.get("key", "")
        ).strip().lower()

        if not key.startswith("soccer_"):
            continue

        country = identify_country(sport)

        if not country:
            continue

        if key in seen:
            continue

        seen.add(key)

        item = {
            "key": key,
            "title": sport.get("title") or key,
            "country": country,
            "country_name": COUNTRY_NAMES[country],
            "active": bool(sport.get("active", False)),
        }

        matching.append(item)

        if item["active"]:
            active.append(item)

    LOG.info(
        "Allowed countries: %s",
        ", ".join(COUNTRIES.keys()),
    )

    LOG.info(
        "Matching competitions: %d",
        len(matching),
    )

    LOG.info(
        "Active competitions: %d",
        len(active),
    )

    for item in matching:

        LOG.info(
            "CATALOG: %s | %s | %s | active=%s",
            item["country"],
            item["title"],
            item["key"],
            item["active"],
        )

    active.sort(
        key=lambda item: (
            item["country"],
            item["key"],
        )
    )

    return active


# =========================================================
# COMPETITION ROTATION
# =========================================================

def rotate_competitions(competitions, state):

    if not competitions:
        return [], 0

    total = len(competitions)

    cursor = int(
        state.get("competition_cursor", 0)
    ) % total

    rotated = (
        competitions[cursor:]
        + competitions[:cursor]
    )

    LOG.info(
        "Competition rotation: starting position %d/%d",
        cursor + 1,
        total,
    )

    return rotated, cursor


# =========================================================
# TELEGRAM
# =========================================================

def telegram(message):

    if not BOT_TOKEN or not CHAT_ID:

        raise RuntimeError(
            "Missing TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID."
        )

    response = SESSION.post(
        f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage",

        json={
            "chat_id": CHAT_ID,
            "text": message,
            "disable_web_page_preview": True,
        },

        timeout=30,
    )

    response.raise_for_status()

    result = response.json()

    if not result.get("ok"):
        raise RuntimeError(
            f"Telegram error: {result}"
        )


# =========================================================
# ODDS EXTRACTION
# =========================================================

def get_market_rows(event):

    rows = []

    for bookmaker in event.get("bookmakers", []):

        book_key = str(
            bookmaker.get("key") or ""
        ).strip()

        book_name = str(
            bookmaker.get("title")
            or book_key
            or "Unnamed bookmaker"
        ).strip()

        if not book_key:
            continue

        for market in bookmaker.get("markets", []):

            market_key = str(
                market.get("key") or ""
            ).strip()

            if market_key not in (
                "h2h",
                "totals",
                "spreads",
            ):
                continue

            for outcome in market.get("outcomes", []):

                price = outcome.get("price")

                name = str(
                    outcome.get("name") or ""
                ).strip()

                if not isinstance(price, (int, float)):
                    continue

                if price <= 1 or not name:
                    continue

                point = outcome.get("point")

                description = str(
                    outcome.get("description") or ""
                ).strip()

                rows.append({

                    "book": book_name,
                    "book_key": book_key,

                    "market": market_key,

                    "selection": name,
                    "name": name,

                    "description": description,

                    "point": point,

                    "price": float(price),

                })

    return rows


def price_key(event_id, row):

    return "|".join([
        str(event_id),
        row["market"],
        str(row["point"]),
        row["selection"],
        row["description"],
        row["book_key"],
    ])


def selection_key(event_id, row):

    return "|".join([
        str(event_id),
        row["market"],
        str(row["point"]),
        row["selection"],
        row["description"],
    ])


# =========================================================
# WEBSITE HISTORY
# =========================================================

def save_snapshot(event, competition, rows, history):

    now = utc_now()

    commence = parse_time(
        event.get("commence_time")
    )

    status = (
        "LIVE"
        if commence and commence <= now
        else "PREMATCH"
    )

    snapshot = {

        "timestamp": now.isoformat(),

        "event_id": str(
            event.get("id") or ""
        ),

        "sport_key": competition["key"],

        "competition": competition["title"],

        "country": competition["country"],

        "country_name": competition["country_name"],

        "home": event.get("home_team") or "Not available",

        "away": event.get("away_team") or "Not available",

        "home_team": event.get("home_team") or "Not available",

        "away_team": event.get("away_team") or "Not available",

        "commence_time": event.get("commence_time"),

        "status": status,

        "score": {
            "home": None,
            "away": None,
        },

        "prices": rows,

    }

    history.append(snapshot)

    return snapshot


# =========================================================
# MOVEMENT DETECTION
# =========================================================

def detect_movements(event, competition, rows, state):

    now = utc_now()

    event_id = str(
        event.get("id") or ""
    )

    home = event.get("home_team") or "Not available"

    away = event.get("away_team") or "Not available"

    match = f"{home} vs {away}"

    selections = defaultdict(list)

    for row in rows:

        selections[
            selection_key(event_id, row)
        ].append(row)

    alerts = []

    for key, selection_rows in selections.items():

        movements = []

        for row in selection_rows:

            pkey = price_key(
                event_id,
                row,
            )

            previous = state["prices"].get(pkey)

            if previous:

                old_price = previous.get("price")

                old_time = parse_time(
                    previous.get("timestamp")
                )

                if (
                    isinstance(old_price, (int, float))
                    and old_price > 1
                    and old_time
                ):

                    age = now - old_time

                    if (
                        timedelta(0)
                        <= age
                        <= timedelta(
                            hours=MAX_COMPARISON_AGE_HOURS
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

            state["prices"][pkey] = {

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

        strongest = movements[0]["drop"]

        market_name = MARKET_NAMES.get(
            representative["market"],
            representative["market"],
        )

        line = ""

        if representative["point"] is not None:

            line = (
                f'\nLine: {representative["point"]}'
            )

        movement_text = "\n".join(

            f'• {item["book"]}: '
            f'{item["old"]:.2f} → '
            f'{item["new"]:.2f} '
            f'(-{item["drop"]:.1f}%)'

            for item in movements[:10]

        )

        message = (

            "🚨 NEXUS CONFIRMED ODDS MOVEMENT\n\n"

            f'Country: {competition["country_name"]}\n'

            f'Competition: {competition["title"]}\n'

            f'Match: {match}\n'

            f'Market: {market_name}\n'

            f'Selection: {representative["selection"]}'

            f'{line}\n\n'

            f'Confirmed bookmakers: {len(unique_books)}\n'

            f'Strongest drop: {strongest:.1f}%\n\n'

            f'BOOKMAKER MOVEMENTS:\n{movement_text}\n\n'

            f'Checked: {now.strftime("%H:%M UTC")}\n'

            '⚠️ Confirmed odds movement, not a guaranteed outcome.'

        )

        alerts.append({

            "selection_key": key,

            "message": message,

            "priority": strongest,

        })

    return alerts


# =========================================================
# MAIN
# =========================================================

def run():

    LOG.info(
        "NEXUS ADVANCED WRONG LINE ENGINE STARTING"
    )

    LOG.info(
        "Markets: %s | Region: %s",
        MARKETS,
        REGIONS,
    )

    LOG.info(
        "Allowed countries: %s",
        ", ".join(COUNTRIES.keys()),
    )

    LOG.info(
        "Rules: drop >= %.1f%% | confirmation >= %d bookmakers | comparison <= %d hours",
        MIN_DROP_PERCENT,
        MIN_MOVING_BOOKMAKERS,
        MAX_COMPARISON_AGE_HOURS,
    )

    if not API_KEY:
        raise RuntimeError(
            "Missing ODDS_API_KEY GitHub Secret."
        )

    state = load_state()

    history = load_history()

    competitions = get_allowed_competitions()

    if not competitions:

        LOG.warning(
            "No active competitions found in allowed countries."
        )

        save_json(STATE_FILE, state)

        save_json(HISTORY_FILE, history)

        return

    rotated, starting_cursor = rotate_competitions(
        competitions,
        state,
    )

    total_competitions = len(rotated)

    max_competitions = max(
        1,
        MAX_CREDITS_PER_RUN
        // EXPECTED_CREDITS_PER_COMPETITION,
    )

    selected = rotated[:max_competitions]

    LOG.info(
        "Available competitions: %d",
        total_competitions,
    )

    LOG.info(
        "Competitions selected this run: %d",
        len(selected),
    )

    all_alerts = []

    prematch_count = 0

    live_count = 0

    snapshots_added = 0

    competitions_scanned = 0

    events_total = 0

    now = utc_now()

    # -----------------------------------------------------
    # SCAN ROTATING COMPETITIONS
    # -----------------------------------------------------

    for competition in selected:

        LOG.info(
            "Scanning: %s | %s | %s",
            competition["title"],
            competition["country"],
            competition["key"],
        )

        # Count every attempted request to avoid getting
        # stuck on an unsupported competition.

        competitions_scanned += 1

        try:

            events = api_get(

                f'/sports/{competition["key"]}/odds',

                {

                    "regions": REGIONS,

                    "markets": MARKETS,

                    "oddsFormat": "decimal",

                    "dateFormat": "iso",

                },

                allow_unsupported=True,

            )

        except Exception:

            LOG.exception(
                "Competition scan failed: %s",
                competition["title"],
            )

            continue

        if not isinstance(events, list):
            events = []

        events_total += len(events)

        LOG.info(
            "Events received from %s: %d",
            competition["title"],
            len(events),
        )

        for event in events:

            commence = parse_time(
                event.get("commence_time")
            )

            if commence and commence <= now:

                live_count += 1

            else:

                prematch_count += 1

            rows = get_market_rows(event)

            if not rows:
                continue

            save_snapshot(
                event,
                competition,
                rows,
                history,
            )

            snapshots_added += 1

            LOG.info(
                "Snapshot: %s vs %s | prices=%d | bookmakers=%d | markets=%s",

                event.get("home_team", "?"),

                event.get("away_team", "?"),

                len(rows),

                len({
                    row["book_key"]
                    for row in rows
                }),

                ",".join(sorted({
                    row["market"]
                    for row in rows
                })),

            )

            all_alerts.extend(

                detect_movements(
                    event,
                    competition,
                    rows,
                    state,
                )

            )

    # -----------------------------------------------------
    # SAVE ROTATION POSITION
    # -----------------------------------------------------

    state["competition_cursor"] = (
        starting_cursor + competitions_scanned
    ) % total_competitions

    LOG.info(
        "Next competition cursor: %d/%d",

        state["competition_cursor"] + 1,

        total_competitions,
    )

    # -----------------------------------------------------
    # SEND ALERTS
    # -----------------------------------------------------

    all_alerts.sort(
        key=lambda item: item["priority"],
        reverse=True,
    )

    sent = 0

    for alert in all_alerts:

        if sent >= MAX_ALERTS_PER_RUN:
            break

        key = alert["selection_key"]

        previous = state["alerts"].get(key)

        previous_time = (
            parse_time(previous)
            if previous
            else None
        )

        if (
            previous_time
            and now - previous_time
            < timedelta(hours=ALERT_COOLDOWN_HOURS)
        ):

            continue

        try:

            telegram(alert["message"])

            state["alerts"][key] = now.isoformat()

            sent += 1

            LOG.info(
                "Telegram alert sent successfully."
            )

        except Exception:

            LOG.exception(
                "Telegram alert failed."
            )

    # -----------------------------------------------------
    # CLEAN OLD PRICE HISTORY
    # -----------------------------------------------------

    cutoff = now - timedelta(
        days=PRICE_BASELINE_DAYS
    )

    state["prices"] = {

        key: value

        for key, value in state["prices"].items()

        if (

            parse_time(value.get("timestamp"))

            and parse_time(
                value.get("timestamp")
            ) >= cutoff

        )

    }

    if len(state["alerts"]) > 3000:

        state["alerts"] = dict(
            list(state["alerts"].items())[-2000:]
        )

    history = history[-MAX_HISTORY_SNAPSHOTS:]

    # -----------------------------------------------------
    # SAVE DATA
    # -----------------------------------------------------

    save_json(
        STATE_FILE,
        state,
    )

    save_json(
        HISTORY_FILE,
        history,
    )

    # -----------------------------------------------------
    # FINAL REPORT
    # -----------------------------------------------------

    LOG.info("----------------------------------------")

    LOG.info("NEXUS FINISHED")

    LOG.info(
        "Allowed countries: %s",
        ", ".join(COUNTRIES.keys()),
    )

    LOG.info(
        "Active competitions in catalog: %d",
        len(competitions),
    )

    LOG.info(
        "Competitions scanned: %d",
        competitions_scanned,
    )

    LOG.info(
        "Events received: %d",
        events_total,
    )

    LOG.info(
        "Prematch events: %d",
        prematch_count,
    )

    LOG.info(
        "Live events: %d",
        live_count,
    )

    LOG.info(
        "Website history snapshots added: %d",
        snapshots_added,
    )

    LOG.info(
        "Total website history snapshots: %d",
        len(history),
    )

    LOG.info(
        "Alerts sent: %d",
        sent,
    )

    LOG.info(
        "Next competition cursor: %d/%d",
        state["competition_cursor"] + 1,
        len(competitions),
    )

    LOG.info("----------------------------------------")


if __name__ == "__main__":

    try:

        run()

    except Exception:

        LOG.exception(
            "NEXUS RUN FAILED"
        )

        raise
