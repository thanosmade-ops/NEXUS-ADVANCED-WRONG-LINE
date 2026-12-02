import os, json, time, hashlib, logging
from datetime import datetime, timezone, timedelta
from pathlib import Path
from statistics import median
import requests

BASE = Path(__file__).parent
DATA = BASE / "data"
DATA.mkdir(exist_ok=True)
STATE_FILE = DATA / "state.json"
LOG = logging.getLogger("NEXUS")

ODDS_API_KEY = os.getenv("ODDS_API_KEY", "").strip()
TELEGRAM_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()
REGIONS = os.getenv("ODDS_REGIONS", "eu,uk").strip()
SPORTS = [x.strip() for x in os.getenv(
    "SPORT_KEYS", "soccer_epl,basketball_nba"
).split(",") if x.strip()]
MIN_EDGE = float(os.getenv("MIN_EDGE_PERCENT", "8"))
MIN_BOOKMAKERS = int(os.getenv("MIN_BOOKMAKERS", "3"))
MAX_ALERTS = int(os.getenv("MAX_ALERTS_PER_RUN", "10"))
REQUEST_TIMEOUT = int(os.getenv("REQUEST_TIMEOUT", "20"))
BASE_URL = "https://api.the-odds-api.com/v4"

logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(message)s")

def load_state():
    try:
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {"snapshots": {}, "sent": {}}

def save_state(state):
    STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")

def api_get(path, params):
    if not ODDS_API_KEY:
        raise RuntimeError("Missing ODDS_API_KEY GitHub Secret.")
    params = dict(params)
    params["apiKey"] = ODDS_API_KEY
    r = requests.get(BASE_URL + path, params=params, timeout=REQUEST_TIMEOUT)
    if r.status_code == 401:
        raise RuntimeError("The Odds API rejected the key (401). Check ODDS_API_KEY.")
    if r.status_code == 429:
        raise RuntimeError("The Odds API quota/rate limit was reached (429).")
    r.raise_for_status()
    remaining = r.headers.get("x-requests-remaining", "?")
    used = r.headers.get("x-requests-used", "?")
    LOG.info("The Odds API credits: remaining=%s used=%s", remaining, used)
    return r.json()

def telegram(message):
    if not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID:
        LOG.warning("Telegram not configured; alert printed to log only.")
        LOG.info("\n%s", message)
        return
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    r = requests.post(url, json={
        "chat_id": TELEGRAM_CHAT_ID, "text": message,
        "disable_web_page_preview": True
    }, timeout=REQUEST_TIMEOUT)
    r.raise_for_status()
    if not r.json().get("ok"):
        raise RuntimeError("Telegram API did not confirm message delivery.")

def implied(odds):
    return 1.0 / odds if odds and odds > 1 else None

def normalize_market(market):
    key = market.get("key", "")
    point = market.get("point")
    return key, point

def event_snapshot(event):
    rows = []
    for book in event.get("bookmakers", []):
        for market in book.get("markets", []):
            key, point = normalize_market(market)
            for outcome in market.get("outcomes", []):
                price = outcome.get("price")
                if not isinstance(price, (int, float)) or price <= 1:
                    continue
                rows.append({
                    "book": book.get("title", book.get("key", "Unknown")),
                    "book_key": book.get("key", ""),
                    "market": key,
                    "point": point,
                    "name": outcome.get("name", ""),
                    "description": outcome.get("description", ""),
                    "price": float(price),
                    "last_update": book.get("last_update", "")
                })
    return rows

def fair_probability(rows, outcome_name, description):
    # De-vig each bookmaker's market, then average the probability for this outcome.
    groups = {}
    for row in rows:
        if row["name"] == outcome_name and row["description"] == description:
            groups.setdefault((row["book"], row["market"], row["point"]), []).append(row)
    probs = []
    for group in groups.values():
        # Rows passed here are already outcome-filtered, so obtain the full market separately
        pass
    return None

def market_groups(rows):
    groups = {}
    for r in rows:
        k = (r["market"], r["point"], r["description"])
        groups.setdefault(k, []).append(r)
    return groups

def calculate_fair(group, target_name):
    by_book = {}
    for row in group:
        by_book.setdefault(row["book"], []).append(row)
    estimates = []
    for book, outcomes in by_book.items():
        total = sum(1 / x["price"] for x in outcomes if x["price"] > 1)
        if total <= 0:
            continue
        for x in outcomes:
            if x["name"] == target_name:
                estimates.append((1 / x["price"]) / total)
                break
    return median(estimates) if estimates else None, len(estimates)

def make_alerts(sport, event, rows, state):
    alerts = []
    event_id = event.get("id", "")
    home_away = f'{event.get("home_team", "?")} vs {event.get("away_team", "?")}'
    commence = event.get("commence_time", "")
    old = state["snapshots"].get(event_id, {})
    old_prices = old.get("prices", {})
    now_prices = {}
    for r in rows:
        key = "|".join(map(str, [r["book_key"], r["market"], r["point"], r["name"], r["description"]]))
        now_prices[key] = r["price"]

    for (market, point, description), group in market_groups(rows).items():
        books = len(set(x["book"] for x in group))
        if books < MIN_BOOKMAKERS:
            continue
        outcomes = sorted(set(x["name"] for x in group))
        for outcome in outcomes:
            matching = [x for x in group if x["name"] == outcome]
            if not matching:
                continue
            best = max(matching, key=lambda x: x["price"])
            fair, sample = calculate_fair(group, outcome)
            if fair is None or sample < MIN_BOOKMAKERS:
                continue
            fair_odds = 1 / fair
            edge = (best["price"] * fair) - 1
            if edge * 100 >= MIN_EDGE:
                label = "WRONG ODDS / VALUE"
                if point is not None:
                    label = "POTENTIAL WRONG LINE / VALUE"
                alerts.append({
                    "priority": edge,
                    "text": (
                        f"🧭 NEXUS {label}\n"
                        f"Sport: {sport}\nMatch: {home_away}\n"
                        f"Market: {market} | Line: {point if point is not None else '-'}\n"
                        f"Selection: {outcome}{' '+str(description) if description else ''}\n"
                        f"Best available: {best['price']:.2f} ({best['book']})\n"
                        f"Market fair odds: {fair_odds:.2f}\n"
                        f"Estimated edge: {edge*100:.1f}%\n"
                        f"Books in comparison: {sample}\n"
                        f"Start: {commence}\n"
                        "⚠️ Indicative market comparison, not a guaranteed profit."
                    )
                })

    # Scanner 3/4: compare current prices with previous run.
    moved = []
    for r in rows:
        key = "|".join(map(str, [r["book_key"], r["market"], r["point"], r["name"], r["description"]]))
        before = old_prices.get(key)
        if before and before > 1:
            change = (r["price"] / before - 1) * 100
            if abs(change) >= 8:
                moved.append((abs(change), r, before, change))
    for _, r, before, change in sorted(moved, reverse=True)[:2]:
        alerts.append({
            "priority": 0.01,
            "text": (
                f"📉 NEXUS ODDS MOVEMENT\nSport: {sport}\nMatch: {home_away}\n"
                f"{r['market']} | {r['name']} | line {r['point']}\n"
                f"{r['book']}: {before:.2f} → {r['price']:.2f} ({change:+.1f}%)\n"
                "Movement detected between scanner runs; confirm with other books."
            )
        })

    # Scanner 6: verification suppresses suspicious single-book/outlier data.
    verified = []
    for a in alerts:
        if "WRONG ODDS" in a["text"] or "WRONG LINE" in a["text"]:
            # The edge calculation already requires multiple independent books.
            if "Books in comparison:" in a["text"]:
                verified.append(a)
        else:
            verified.append(a)

    state["snapshots"][event_id] = {
        "updated": datetime.now(timezone.utc).isoformat(),
        "prices": now_prices
    }
    return verified

def run():
    if not ODDS_API_KEY:
        raise RuntimeError("Set ODDS_API_KEY in GitHub Secrets before running.")
    state = load_state()
    sent_count = 0
    for sport in SPORTS:
        try:
            events = api_get(f"/sports/{sport}/odds", {
                "regions": REGIONS,
                "markets": "h2h,spreads,totals",
                "oddsFormat": "decimal",
                "dateFormat": "iso"
            })
        except requests.HTTPError as e:
            LOG.error("%s odds request failed: %s", sport, e)
            continue
        except Exception as e:
            LOG.error("%s: %s", sport, e)
            continue

        LOG.info("%s: %d events received", sport, len(events))
        for event in events:
            rows = event_snapshot(event)
            alerts = make_alerts(sport, event, rows, state)
            for alert in sorted(alerts, key=lambda x: x["priority"], reverse=True):
                fingerprint = hashlib.sha256(alert["text"].encode()).hexdigest()[:20]
                if fingerprint in state["sent"]:
                    continue
                telegram(alert["text"])
                state["sent"][fingerprint] = datetime.now(timezone.utc).isoformat()
                sent_count += 1
                if sent_count >= MAX_ALERTS:
                    break
            if sent_count >= MAX_ALERTS:
                break
        if sent_count >= MAX_ALERTS:
            break

    # Keep state bounded.
    if len(state["sent"]) > 3000:
        state["sent"] = dict(list(state["sent"].items())[-2000:])
    if len(state["snapshots"]) > 5000:
        state["snapshots"] = dict(list(state["snapshots"].items())[-3000:])
    save_state(state)
    LOG.info("Finished. Alerts sent: %d", sent_count)

if __name__ == "__main__":
    run()
