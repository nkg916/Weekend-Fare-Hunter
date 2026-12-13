#!/usr/bin/env python3
"""Weekend Fare Hunter.

Every run: for each upcoming Fri->Sun window, ask Google Travel Explore (via SerpApi)
for the cheapest round trips from your home airport to ANYWHERE. Compare against each
destination's own price history, and push a phone notification for real deals only.

Env vars:
  SERPAPI_API_KEY    required (unless --demo)
  NTFY_TOPIC         required for phone alerts (any hard-to-guess string)
  ANTHROPIC_API_KEY  optional - lets Claude write/rank the alert digest
"""
import argparse, json, os, random, statistics, sys
from datetime import date, timedelta
from pathlib import Path

import requests

ROOT = Path(__file__).parent
CFG = json.loads((ROOT / "config.json").read_text())
HIST_PATH = ROOT / "history.json"


# ---------- date helpers ----------
def upcoming_fridays(n, today):
    days = (4 - today.weekday()) % 7
    first = today + timedelta(days=days or 7)  # never "today"; need lead time
    return [first + timedelta(weeks=i) for i in range(n)]


# ---------- data source ----------
def fetch_window(friday, sunday):
    params = {
        "engine": "google_travel_explore",
        "departure_id": CFG["origin"],
        "outbound_date": friday.isoformat(),
        "return_date": sunday.isoformat(),
        "type": 1,
        "stops": CFG["stops"],
        "max_duration": CFG["max_duration_minutes"],
        "travel_mode": 1,
        "currency": CFG["currency"],
        "adults": CFG["adults"],
        "gl": "us",
        "hl": "en",
        "api_key": os.environ["SERPAPI_API_KEY"],
    }
    r = requests.get("https://serpapi.com/search.json", params=params, timeout=90)
    r.raise_for_status()
    data = r.json()
    if data.get("error"):
        raise RuntimeError(data["error"])
    return data.get("destinations", [])


def demo_window(friday, sunday):
    rnd = random.Random(f"{friday}")
    spots = [("LAS", "Las Vegas"), ("DEN", "Denver"), ("MSY", "New Orleans"), ("CUN", "Cancun"),
             ("ORD", "Chicago"), ("MCO", "Orlando"), ("SAN", "San Diego"), ("NYC", "New York"),
             ("SEA", "Seattle"), ("MIA", "Miami")]
    base = {"LAS": 130, "DEN": 140, "MSY": 150, "CUN": 260, "ORD": 160, "MCO": 170,
            "SAN": 190, "NYC": 250, "SEA": 240, "MIA": 200}
    out = []
    for code, name in spots:
        price = int(base[code] * rnd.uniform(0.9, 1.15))
        if rnd.random() < 0.12:
            price = int(base[code] * 0.4)  # flash fare
        out.append({"name": name, "country": "United States", "destination_airport": {"code": code},
                    "start_date": friday.isoformat(), "end_date": sunday.isoformat(),
                    "flight_price": price, "flight_duration": 180, "number_of_stops": 0,
                    "airline": "Demo Air"})
    return out


# ---------- history ----------
def load_hist():
    if HIST_PATH.exists():
        return json.loads(HIST_PATH.read_text())
    return {"obs": {}, "alerted": {}}


def save_hist(h, today):
    cutoff = (today - timedelta(days=CFG["history_days"])).isoformat()
    for code in list(h["obs"]):
        h["obs"][code] = [o for o in h["obs"][code] if o["d"] >= cutoff]
        if not h["obs"][code]:
            del h["obs"][code]
    h["alerted"] = {k: v for k, v in h["alerted"].items() if k.split("|")[1] >= today.isoformat()}
    HIST_PATH.write_text(json.dumps(h, indent=1))


# ---------- core ----------
def gflights_link(code, start, end):
    return (f"https://www.google.com/travel/flights?q=Flights+from+{CFG['origin']}"
            f"+to+{code}+on+{start}+through+{end}")


def collect(fetch, today):
    best = {}  # (code, start) -> entry
    for fri in upcoming_fridays(CFG["weeks_ahead"], today):
        sun = fri + timedelta(days=2)
        try:
            dests = fetch(fri, sun)
        except Exception as e:  # keep going if one window fails
            print(f"warn: {fri} failed: {e}", file=sys.stderr)
            continue
        for d in dests:
            price = d.get("flight_price")
            code = (d.get("destination_airport") or {}).get("code")
            if not price or not code:
                continue
            key = (code, d.get("start_date", fri.isoformat()))
            # several "cities" can share one airport; keep the airport's own label if present
            is_direct = "location" not in (d.get("destination_airport") or {})
            cur = best.get(key)
            if cur is None or (is_direct and not cur["direct"]) or price < cur["price"]:
                best[key] = {"code": code, "name": d["name"], "country": d.get("country", ""),
                             "start": key[1], "end": d.get("end_date", sun.isoformat()),
                             "price": int(price), "stops": d.get("number_of_stops"),
                             "airline": d.get("airline", ""), "direct": is_direct}
    return list(best.values())


def find_deals(entries, hist, today):
    deals = []
    for e in entries:
        past = [o["p"] for o in hist["obs"].get(e["code"], []) if o["d"] < today.isoformat()]
        if len(past) >= CFG["baseline_min_samples"]:
            base = statistics.median(past)
            saving = base - e["price"]
            if saving >= CFG["min_saving_usd"] and saving / base * 100 >= CFG["min_drop_pct"]:
                e.update(baseline=int(base), saving=int(saving), basis="vs its usual price")
                deals.append(e)
        elif e["price"] <= CFG["cold_start_cap_usd"]:
            e.update(baseline=None, saving=CFG["cold_start_cap_usd"] - e["price"],
                     basis="under cold-start cap (still learning this route)")
            deals.append(e)
    fresh = []
    for e in deals:
        k = f"{e['code']}|{e['start']}"
        prev = hist["alerted"].get(k)
        if prev is None or e["price"] <= prev * 0.9:
            fresh.append(e)
    fresh.sort(key=lambda x: -x["saving"])
    return fresh[: CFG["max_alerts_per_run"]]


def record(entries, hist, today):
    for e in entries:
        hist["obs"].setdefault(e["code"], []).append(
            {"d": today.isoformat(), "trip": e["start"], "p": e["price"]})


def plain_digest(deals):
    lines = []
    for e in deals:
        when = date.fromisoformat(e["start"]).strftime("%b %-d")
        extra = f" (usually ~${e['baseline']})" if e["baseline"] else " (new route, cheap in absolute terms)"
        stops = "nonstop" if e["stops"] == 0 else f"{e['stops']} stop"
        lines.append(f"{e['name']} ({e['code']}) ${e['price']} RT, Fri {when} -> Sun, {stops}, "
                     f"{e['airline']}{extra}\n{gflights_link(e['code'], e['start'], e['end'])}")
    return "\n\n".join(lines)


def claude_digest(deals):
    key = os.environ.get("ANTHROPIC_API_KEY")
    if not key:
        return None
    payload = [{k: e[k] for k in ("name", "code", "country", "start", "end", "price", "baseline",
                                  "stops", "airline", "basis")} for e in deals]
    prompt = (
        "You are my flight-deal scout. I live in Dallas (DFW) and want cheap Fri-Sun weekend trips. "
        "Below are deals that just appeared (prices are round-trip, USD). Rank them best-first and write a "
        "tight push-notification digest: one or two lines per deal with the price, dates, and a quick note "
        "on why it is or isn't worth it (weather/season, events you are confident about, bag-fee risk on "
        "budget carriers, red-eye or odd timing risk). Be honest if a deal is mediocre. Do not invent "
        "facts you are unsure of. Plain text, no markdown, under 1200 characters, no links.\n\n"
        + json.dumps(payload))
    try:
        r = requests.post("https://api.anthropic.com/v1/messages",
                          headers={"x-api-key": key, "anthropic-version": "2023-06-01",
                                   "content-type": "application/json"},
                          json={"model": CFG["claude_model"], "max_tokens": 800,
                                "messages": [{"role": "user", "content": prompt}]}, timeout=60)
        r.raise_for_status()
        text = "".join(b.get("text", "") for b in r.json()["content"])
        links = "\n".join(f"{e['code']}: {gflights_link(e['code'], e['start'], e['end'])}" for e in deals)
        return text.strip() + "\n\nVerify before booking:\n" + links
    except Exception as ex:
        print(f"warn: Claude digest failed, using plain digest: {ex}", file=sys.stderr)
        return None


def notify(title, body, dry):
    topic = os.environ.get("NTFY_TOPIC")
    if dry or not topic:
        print(f"\n=== {title} ===\n{body}\n")
        if not dry:
            print("warn: NTFY_TOPIC not set, nothing pushed", file=sys.stderr)
        return
    requests.post(f"https://ntfy.sh/{topic}", data=body.encode("utf-8"),
                  headers={"Title": title, "Tags": "airplane", "Priority": "high"}, timeout=30
                  ).raise_for_status()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--demo", action="store_true", help="fake data, no network/API keys, no history writes")
    ap.add_argument("--today", help="override today (YYYY-MM-DD), for testing")
    a = ap.parse_args()
    today = date.fromisoformat(a.today) if a.today else date.today()

    fetch = demo_window if a.demo else fetch_window
    if not a.demo and not os.environ.get("SERPAPI_API_KEY"):
        sys.exit("SERPAPI_API_KEY is not set")

    hist = load_hist()
    entries = collect(fetch, today)
    if not entries:
        sys.exit("No results at all this run (API problem?). History left untouched.")
    deals = find_deals(entries, hist, today)
    print(f"{len(entries)} fares scanned, {len(deals)} new deals")
    if deals:
        body = (claude_digest(deals) if not a.demo else None) or plain_digest(deals)
        notify(f"{len(deals)} cheap weekend flight{'s' if len(deals) > 1 else ''} from {CFG['origin']}",
               body, dry=a.demo)
        for e in deals:
            hist["alerted"][f"{e['code']}|{e['start']}"] = e["price"]
    if not a.demo:
        record(entries, hist, today)
        save_hist(hist, today)


if __name__ == "__main__":
    main()
