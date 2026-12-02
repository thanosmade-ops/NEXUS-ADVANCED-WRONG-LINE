
import os
import json
import hashlib
import logging
from datetime import datetime, timezone
from pathlib import Path
from statistics import median

import requests

BASE = Path(__file__).parent
DATA = BASE / "data"
DATA.mkdir(exist_ok=True)
STATE_FILE = DATA / "state.json"

ODDS_API_KEY = os.getenv("ODDS_API_KEY", "").strip()
TELEGRAM_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()

REGIONS = os.getenv("ODDS_REGIONS", "eu,uk").strip()
MIN_EDGE = float(os.getenv("MIN_EDGE_PERCENT", "8"))
MIN_BOOKMAKERS = int(os.getenv("MIN_BOOKMAKERS", "3"))
MAX_ALERTS = min(int(os.getenv("MAX_ALERTS_PER_RUN", "5")), 5)
REQUEST_TIMEOUT = 25

ALLOWED_COUNTRIES = {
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

BASE_URL = "https://api.the-odds-api.com/v4"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s"
)
LOG = logging.getLogger("NEXUS")


def load_state():
    try:
        state = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        state.setdefault("snapshots", {})
        state.setdefault("sent", {})
        return state
    except Exception:
        return {"snapshots": {}, "sent": {}}


def save_state(state):
    STATE_FILE.write_text(
        json.dumps(state, ensure_ascii=False, indent=2),
        encoding="utf-8"
    )


def api_get(path, params=None):
    if not ODDS_API_KEY:
        raise RuntimeError("Missing ODDS_API_KEY GitHub Secret.")

    params = dict(params or {})
    params["apiKey"] = ODDS_API_KEY

    response = requests.get(
        BASE_URL + path,
        params=params,
        timeout=REQUEST_TIMEOUT
    )

    if response.status_code == 401:
        raise RuntimeError("The Odds API rejected ODDS_API_KEY.")
    if response.status_code == 429:
        raise RuntimeError("The Odds API quota/rate limit was reached.")

    response.raise_for_status()

    remaining = response.headers.get("x-requests-remaining", "?")
    used = response.headers.get("x-requests-used", "?")
    LOG.info("The Odds API credits: remaining=%s used=%s", remaining, used)

    return response.json()


def get_allowed_sports():
    """Discover only soccer competitions belonging to allowed countries."""
    sports = api_get("/sports", {"all": "true"})

    selected = []

    for sport in sports:
        key = str(sport.get("key", "")).lower()
        title = str(sport.get("title", "")).lower()
        searchable = key + " " + title

        if not key.startswith("soccer_"):
            continue

        if not sport.get("active", False):
            continue

        for country_code, aliases in ALLOWED_COUNTRIES.items():
            if any(alias in searchable for alias in aliases):
                selected.append((key, country_code, sport.get("title", key)))
                break

    selected.sort(key=lambda item: (item[1], item[0]))

    LOG.info(
        "Allowed countries: %s",
        ", ".join(ALLOWED_COUNTRIES.keys())
    )
    LOG.info("Allowed soccer competitions found: %d", len(selected))

    for key, code, title in selected:
        LOG.info("ALLOWED: %s | %s | %s", code, title, key)

    return selected


def telegram(message):
    if not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID:
        LOG.warning("Telegram not configured.")
        LOG.info("%s", message)
        return

    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"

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
        raise RuntimeError(f"Telegram error: {result}")


def event_snapshot(event):
    rows = []

    for book in event.get("bookmakers", []):
        for market in book.get("markets", []):
            for outcome in market.get("outcomes", []):
                price = outcome.get("price")

                if not isinstance(price, (int, float)) or price <= 1:
                    continue

                rows.append({
                    "book": book.get("title", book.get("key", "Unknown")),
                    "book_key": book.get("key", ""),
                    "market": market.get("key", ""),
                    "point": market.get("point"),
                    "name": outcome.get("name", ""),
                    "description": outcome.get("description", ""),
                    "price": float(price)
                })

    return rows


def market_groups(rows):
    groups = {}

    for row in rows:
        key = (
            row["market"],
            row["point"],
            row["description"]
        )
        groups.setdefault(key, []).append(row)

    return groups


def calculate_fair(group, target_name):
    by_book = {}

    for row in group:
        by_book.setdefault(row["book"], []).append(row)

    estimates = []

    for outcomes in by_book.values():
        total = sum(
            1 / item["price"]
            for item in outcomes
            if item["price"] > 1
        )

        if total <= 0:
            continue

        for item in outcomes:
            if item["name"] == target_name:
                estimates.append((1 / item["price"]) / total)
                break

    return (
        median(estimates) if estimates else None,
        len(estimates)
    )


def make_alerts(sport, country_code, event, rows, state):
    alerts = []

    event_id = event.get("id", "")
    home_away = (
        f'{event.get("home_team", "?")} vs '
        f'{event.get("away_team", "?")}'
    )
    commence = event.get("commence_time", "")

    old = state["snapshots"].get(event_id, {})
    old_prices = old.get("prices", {})
    now_prices = {}

    for row in rows:
        key = "|".join(map(str, [
            row["book_key"],
            row["market"],
            row["point"],
            row["name"],
            row["description"]
        ]))
        now_prices[key] = row["price"]

    for (market, point, description), group in market_groups(rows).items():
        books = len(set(row["book"] for row in group))

        if books < MIN_BOOKMAKERS:
            continue

        outcomes = sorted(set(row["name"] for row in group))

        for outcome in outcomes:
            matching = [
                row for row in group
                if row["name"] == outcome
            ]

            if not matching:
                continue

            best = max(matching, key=lambda row: row["price"])
            fair, sample = calculate_fair(group, outcome)

            if fair is None or sample < MIN_BOOKMAKERS:
                continue

            fair_odds = 1 / fair
            edge = (best["price"] * fair) - 1

            if edge * 100 < MIN_EDGE:
                continue

            label = (
                "POTENTIAL WRONG LINE / VALUE"
                if point is not None
                else "WRONG ODDS / VALUE"
            )

            alerts.append({
                "priority": edge,
                "text": (
                    f"🧭 NEXUS {label}\n"
                    f"Country: {country_code}\n"
                    f"Competition: {sport}\n"
                    f"Match: {home_away}\n"
                    f"Market: {market} | Line: "
                    f"{point if point is not None else '-'}\n"
                    f"Selection: {outcome}"
                    f"{' ' + str(description) if description else ''}\n"
                    f"Best available: {best['price']:.2f} "
                    f"({best['book']})\n"
                    f"Market fair odds: {fair_odds:.2f}\n"
                    f"Estimated edge: {edge * 100:.1f}%\n"
                    f"Books in comparison: {sample}\n"
                    f"Start: {commence}\n"
                    "⚠️ Indicative market comparison, not guaranteed profit."
                )
            })

    moved = []

    for row in rows:
        key = "|".join(map(str, [
            row["book_key"],
            row["market"],
            row["point"],
            row["name"],
            row["description"]
        ]))

        before = old_prices.get(key)

        if before and before > 1:
            change = (row["price"] / before - 1) * 100

            if abs(change) >= 8:
                moved.append((abs(change), row, before, change))

    for _, row, before, change in sorted(
        moved,
        key=lambda item: item[0],
        reverse=True
    )[:2]:
        alerts.append({
            "priority": 0.01,
            "text": (
                f"📉 NEXUS ODDS MOVEMENT\n"
                f"Country: {country_code}\n"
                f"Competition: {sport}\n"
                f"Match: {home_away}\n"
                f"{row['market']} | {row['name']} | "
                f"Line: {row['point']}\n"
                f"{row['book']}: {before:.2f} → "
                f"{row['price']:.2f} ({change:+.1f}%)\n"
                "Movement detected between scanner runs."
            )
        })

    state["snapshots"][event_id] = {
        "updated": datetime.now(timezone.utc).isoformat(),
        "prices": now_prices
    }

    return alerts


def run():
    if not ODDS_API_KEY:
        raise RuntimeError("Set ODDS_API_KEY in GitHub Secrets.")

    state = load_state()
    sent_count = 0

    competitions = get_allowed_sports()

    if not competitions:
        LOG.warning(
            "No active competitions found for the allowed countries. "
            "No alerts will be sent."
        )

    for sport, country_code, title in competitions:
        if sent_count >= MAX_ALERTS:
            break

        try:
            events = api_get(
                f"/sports/{sport}/odds",
                {
                    "regions": REGIONS,
                    "markets": "h2h,spreads,totals",
                    "oddsFormat": "decimal",
                    "dateFormat": "iso"
                }
            )

        except Exception as error:
            LOG.error("%s failed: %s", sport, error)
            continue

        LOG.info(
            "%s (%s): %d events received",
            title,
            country_code,
            len(events)
        )

        for event in events:
            if sent_count >= MAX_ALERTS:
                break

            rows = event_snapshot(event)

            alerts = make_alerts(
                sport,
                country_code,
                event,
                rows,
                state
            )

            for alert in sorted(
                alerts,
                key=lambda item: item["priority"],
                reverse=True
            ):
                if sent_count >= MAX_ALERTS:
                    break

                fingerprint = hashlib.sha256(
                    alert["text"].encode()
                ).hexdigest()[:20]

                if fingerprint in state["sent"]:
                    continue

                telegram(alert["text"])

                state["sent"][fingerprint] = (
                    datetime.now(timezone.utc).isoformat()
                )

                sent_count += 1

    if len(state["sent"]) > 3000:
        state["sent"] = dict(
            list(state["sent"].items())[-2000:]
        )

    if len(state["snapshots"]) > 5000:
        state["snapshots"] = dict(
            list(state["snapshots"].items())[-3000:]
        )

    save_state(state)

    LOG.info("Finished. Alerts sent: %d", sent_count)


if __name__ == "__main__":
    run()
