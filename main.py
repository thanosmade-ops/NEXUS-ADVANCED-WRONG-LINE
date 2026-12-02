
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
# Football | Full Time H2H | Multi-country competition scan
# =========================================================

BASE = Path(__file__).parent
DATA = BASE / "data"
DATA.mkdir(exist_ok=True)

STATE_FILE = DATA / "state.json"
HISTORY_FILE = DATA / "odds_history.json"

API_KEY = os.getenv("ODDS_API_KEY", "").strip()
BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()

REGIONS = "eu"
MARKETS = "h2h"

MIN_DROP_PERCENT = 10.0
MIN_MOVING_BOOKMAKERS = 3
MAX_ALERTS_PER_RUN = 5
MAX_COMPARISON_AGE_HOURS = 6
ALERT_COOLDOWN_HOURS = 6
MAX_HISTORY_SNAPSHOTS = 4000

BASE_URL = "https://api.the-odds-api.com/v4"

# Country aliases used to identify competitions in the API catalog.
COUNTRIES = {
    "CM": ["cameroon"],
    "UG": ["uganda"],
    "MX": ["mexico"],
    "IN": ["india"],
    "ID": ["indonesia"],
    "CO": ["colombia"],
    "PY": ["paraguay"],
}

MARKET_NAMES = {
    "h2h": "FULL TIME 1X2",
}

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s"
)
LOG = logging.getLogger("NEXUS")

SESSION = requests.Session()


# =========================================================
# TIME / FILES
# =========================================================

def utc_now():
    return datetime.now(timezone.utc)


def parse_time(value):
    try:
        if not value:
            return None

        parsed = datetime.fromisoformat(
            str(value).replace("Z", "+00:00")
        )

        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)

        return parsed.astimezone(timezone.utc)

    except Exception:
        return None


def load_json(path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def save_json(path, data):
    path.write_text(
        json.dumps(data, indent=2, ensure_ascii=False),
        encoding="utf-8"
    )


def load_state():
    state = load_json(STATE_FILE, {})

    if not isinstance(state, dict):
        state = {}

    state.setdefault("prices", {})
    state.setdefault("alerts", {})
    state.setdefault("competition_cursor", 0)

    return state


def load_history():
    history = load_json(HISTORY_FILE, [])
    return history if isinstance(history, list) else []


# =========================================================
# ODDS API
# =========================================================

def api_get(path, params=None, allow_unsupported=False):
    if not API_KEY:
        raise RuntimeError("Missing ODDS_API_KEY.")

    query = dict(params or {})
    query["apiKey"] = API_KEY

    response = SESSION.get(
        BASE_URL + path,
        params=query,
        timeout=40
    )

    # Log quota headers even when an endpoint returns an error.
    LOG.info(
        "API credits: remaining=%s | used=%s | last=%s",
        response.headers.get("x-requests-remaining", "?"),
        response.headers.get("x-requests-used", "?"),
        response.headers.get("x-requests-last", "?")
    )

    if response.status_code == 401:
        raise RuntimeError("Invalid Odds API key.")

    if response.status_code == 429:
        raise RuntimeError("Odds API rate limit reached.")

    if allow_unsupported and response.status_code in (404, 422):
        LOG.warning(
            "Competition/optional endpoint unavailable: %s | HTTP %s",
            path,
            response.status_code
        )
        return []

    response.raise_for_status()

    try:
        return response.json()
    except ValueError:
        raise RuntimeError("Odds API returned invalid JSON.")


# =========================================================
# COMPETITION DISCOVERY
# =========================================================

def normalize_text(value):
    value = str(value or "").lower()
    value = value.replace("_", " ")
    value = value.replace("-", " ")
    value = re.sub(r"[^a-z0-9 ]+", " ", value)
    return " ".join(value.split())


def identify_country(sport):
    searchable_parts = [
        sport.get("key", ""),
        sport.get("title", ""),
        sport.get("group", ""),
        sport.get("description", ""),
    ]

    searchable = " " + normalize_text(
        " ".join(str(x) for x in searchable_parts)
    ) + " "

    for country, aliases in COUNTRIES.items():
        for alias in aliases:
            normalized_alias = normalize_text(alias)

            if f" {normalized_alias} " in searchable:
                return country

    return None


def get_allowed_competitions():
    sports = api_get("/sports", {"all": "true"})

    if not isinstance(sports, list):
        LOG.warning("Sports catalog returned unexpected data.")
        return []

    allowed = []
    seen = set()

    for sport in sports:
        key = str(sport.get("key", "")).lower().strip()

        # Football only.
        if not key.startswith("soccer_"):
            continue

        country = identify_country(sport)

        if not country:
            continue

        if key in seen:
            continue

        seen.add(key)

        allowed.append({
            "key": key,
            "title": sport.get("title") or key,
            "country": country,
            "active": bool(sport.get("active", False))
        })

    # Active competitions first, then inactive catalog entries.
    # Inactive entries are retained because the user wants all
    # competitions listed by the provider to be discoverable.
    allowed.sort(
        key=lambda item: (
            not item["active"],
            item["country"],
            item["key"]
        )
    )

    LOG.info(
        "Allowed countries: %s",
        ", ".join(COUNTRIES.keys())
    )

    LOG.info(
        "Football competitions matching countries: %d",
        len(allowed)
    )

    active_count = sum(
        1 for item in allowed if item["active"]
    )

    LOG.info(
        "Active competitions in catalog: %d",
        active_count
    )

    for item in allowed:
        LOG.info(
            "AVAILABLE: %s | %s | %s | active=%s",
            item["country"],
            item["title"],
            item["key"],
            item["active"]
        )

    return allowed


def choose_competition(competitions, state):
    if not competitions:
        return None

    try:
        cursor = int(state.get("competition_cursor", 0))
    except (TypeError, ValueError):
        cursor = 0

    cursor %= len(competitions)

    selected = competitions[cursor]

    state["competition_cursor"] = (
        cursor + 1
    ) % len(competitions)

    return selected


# =========================================================
# SCORES
# =========================================================

def get_scores(sport_key):
    try:
        scores = api_get(
            f"/sports/{sport_key}/scores",
            {},
            allow_unsupported=True
        )

        return scores if isinstance(scores, list) else []

    except Exception as exc:
        LOG.warning("Could not retrieve scores: %s", exc)
        return []


def score_lookup(scores):
    result = {}

    for event in scores:
        event_id = str(event.get("id", ""))
        score_data = event.get("scores")

        if not event_id or not score_data:
            continue

        values = {
            item.get("name"): item.get("score")
            for item in score_data
        }

        result[event_id] = {
            "home": values.get(event.get("home_team")),
            "away": values.get(event.get("away_team")),
            "completed": event.get("completed", False),
            "last_update": event.get("last_update")
        }

    return result


# =========================================================
# TELEGRAM
# =========================================================

def telegram(message):
    if not BOT_TOKEN or not CHAT_ID:
        raise RuntimeError("Missing Telegram GitHub Secrets.")

    response = SESSION.post(
        f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage",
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
        raise RuntimeError(f"Telegram error: {result}")


# =========================================================
# ODDS EXTRACTION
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

            # Full-time 1X2 only.
            if market_key != "h2h":
                continue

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
                    "price": float(price)
                })

    return rows


def price_key(event_id, row):
    return "|".join([
        str(event_id),
        row["market"],
        str(row["point"]),
        row["name"],
        row["book_key"]
    ])


def selection_key(event_id, row):
    return "|".join([
        str(event_id),
        row["market"],
        str(row["point"]),
        row["name"],
        row["description"]
    ])


# =========================================================
# WEBSITE HISTORY
# =========================================================

def save_snapshot(event, competition, rows, scores, history):
    event_id = str(event.get("id", ""))
    score = scores.get(event_id, {})

    commence = parse_time(event.get("commence_time"))
    now = utc_now()

    if score.get("completed"):
        status = "completed"
    elif commence and commence <= now:
        status = "live"
    else:
        status = "scheduled"

    snapshot = {
        "timestamp": now.isoformat(),
        "event_id": event_id,
        "sport_key": competition["key"],
        "competition": competition["title"],
        "country": competition["country"],
        "home_team": event.get("home_team"),
        "away_team": event.get("away_team"),
        "commence_time": event.get("commence_time"),
        "status": status,
        "score": {
            "home": score.get("home"),
            "away": score.get("away")
        },
        "prices": rows
    }

    history.append(snapshot)

    return snapshot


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
            selection_key(event_id, row)
        ].append(row)

    alerts = []

    for key, selection_rows in selections.items():
        movements = []

        for row in selection_rows:
            pkey = price_key(event_id, row)
            previous = state["prices"].get(pkey)

            if previous:
                old_price = previous.get("price")
                old_time = parse_time(
                    previous.get("timestamp", "")
                )

                if (
                    isinstance(old_price, (int, float))
                    and old_time
                    and old_price > 1
                ):
                    age = now - old_time

                    if timedelta(0) <= age <= timedelta(
                        hours=MAX_COMPARISON_AGE_HOURS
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

            state["prices"][pkey] = {
                "price": row["price"],
                "timestamp": now.isoformat()
            }

        unique_books = {
            item["book"] for item in movements
        }

        if len(unique_books) < MIN_MOVING_BOOKMAKERS:
            continue

        movements.sort(
            key=lambda item: item["drop"],
            reverse=True
        )

        representative = selection_rows[0]
        strongest = movements[0]["drop"]

        movement_text = "\n".join(
            f'• {m["book"]}: {m["old"]:.2f} → '
            f'{m["new"]:.2f} (-{m["drop"]:.1f}%)'
            for m in movements[:10]
        )

        market_name = MARKET_NAMES.get(
            representative["market"],
            representative["market"]
        )

        message = (
            "🚨 NEXUS CONFIRMED ODDS MOVEMENT\n\n"
            f'Country: {competition["country"]}\n'
            f'Competition: {competition["title"]}\n'
            f'Match: {match}\n'
            f'Market: {market_name}\n'
            f'Selection: {representative["name"]}\n\n'
            f'Confirmed bookmakers: {len(unique_books)}\n'
            f'Strongest drop: {strongest:.1f}%\n\n'
            f'BOOKMAKER MOVEMENTS:\n{movement_text}\n\n'
            f'Checked: {now.strftime("%H:%M UTC")}\n'
            '⚠️ Confirmed odds movement, '
            'not a guaranteed betting opportunity.'
        )

        alerts.append({
            "selection_key": key,
            "message": message,
            "priority": strongest
        })

    return alerts


# =========================================================
# MAIN
# =========================================================

def run():
    LOG.info("NEXUS ADVANCED WRONG LINE ENGINE STARTING")
    LOG.info("Markets: %s | Region: %s", MARKETS, REGIONS)

    LOG.info(
        "Rules: drop >= %.1f%% | confirmation >= %d bookmakers | comparison <= %d hours",
        MIN_DROP_PERCENT,
        MIN_MOVING_BOOKMAKERS,
        MAX_COMPARISON_AGE_HOURS
    )

    state = load_state()
    history = load_history()

    competitions = get_allowed_competitions()

    if not competitions:
        LOG.warning(
            "No competitions found for the configured countries."
        )
        save_json(STATE_FILE, state)
        save_json(HISTORY_FILE, history)
        return

    competition = choose_competition(
        competitions,
        state
    )

    LOG.info(
        "Scanning competition: %s (%s) | active=%s",
        competition["title"],
        competition["country"],
        competition["active"]
    )

    # One competition per run to protect the free API quota.
    events = api_get(
        f'/sports/{competition["key"]}/odds',
        {
            "regions": REGIONS,
            "markets": MARKETS,
            "oddsFormat": "decimal",
            "dateFormat": "iso"
        },
        allow_unsupported=True
    )

    if not isinstance(events, list):
        events = []

    LOG.info("Events received: %d", len(events))

    # Scores are requested only when odds events exist.
    # This avoids an unnecessary API request on empty competitions.
    if events:
        scores = get_scores(competition["key"])
    else:
        scores = []

    scores_by_id = score_lookup(scores)

    LOG.info("Score records received: %d", len(scores))

    all_alerts = []
    prematch_count = 0
    live_count = 0
    snapshots_added = 0

    now = utc_now()

    for event in events:
        commence = parse_time(
            event.get("commence_time", "")
        )

        if commence and commence > now:
            prematch_count += 1
        else:
            live_count += 1

        rows = get_market_rows(event)

        if not rows:
            continue

        save_snapshot(
            event,
            competition,
            rows,
            scores_by_id,
            history
        )

        snapshots_added += 1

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

    for alert in all_alerts:
        if sent >= MAX_ALERTS_PER_RUN:
            break

        key = alert["selection_key"]
        previous = state["alerts"].get(key)

        if previous:
            previous_time = parse_time(previous)

            if (
                previous_time
                and now - previous_time
                < timedelta(hours=ALERT_COOLDOWN_HOURS)
            ):
                continue

        telegram(alert["message"])

        state["alerts"][key] = now.isoformat()
        sent += 1

    # Keep stored price baselines for 7 days.
    cutoff = now - timedelta(days=7)

    state["prices"] = {
        key: value
        for key, value in state["prices"].items()
        if (
            parse_time(value.get("timestamp", ""))
            and parse_time(value.get("timestamp", "")) >= cutoff
        )
    }

    if len(state["alerts"]) > 3000:
        state["alerts"] = dict(
            list(state["alerts"].items())[-2000:]
        )

    history = history[-MAX_HISTORY_SNAPSHOTS:]

    save_json(STATE_FILE, state)
    save_json(HISTORY_FILE, history)

    LOG.info("----------------------------------------")
    LOG.info("NEXUS FINISHED")
    LOG.info("Competitions in catalog: %d", len(competitions))
    LOG.info("Competition scanned: %s", competition["title"])
    LOG.info("Events received: %d", len(events))
    LOG.info("Prematch events: %d", prematch_count)
    LOG.info("Live events: %d", live_count)
    LOG.info("Score records: %d", len(scores))
    LOG.info("Website history snapshots added: %d", snapshots_added)
    LOG.info("Total website history snapshots: %d", len(history))
    LOG.info("Alerts sent: %d", sent)
    LOG.info("----------------------------------------")


if __name__ == "__main__":
    try:
        run()
    except Exception:
        LOG.exception("NEXUS RUN FAILED")
        raise
