#!/usr/bin/env python3
"""Weekend Fare Hunter v2 - two tiers (low-cost vs full-service), 0-60 days out.

Env vars:
  SERPAPI_API_KEY    required (unless --demo)
  NTFY_TOPIC         required for phone alerts
  ANTHROPIC_API_KEY  optional - Claude ranks deals and writes the digest
"""
import argparse, json, os, random, statistics, sys
from datetime import date, timedelta
from pathlib import Path

import requests

ROOT = Path(__file__).parent
CFG = json.loads((ROOT / "config.json").read_text())
HIST_PATH = ROOT / "history.json"
TIERS = CFG["tiers"]


# ---------- dates ----------
def upcoming_fridays(max_days, today):
    first = today + timedelta(days=((4 - today.weekday()) % 7) or 7)
    out, d = [], first
    while (d - today).days <= max_days:
        out.append(d)
        d += timedelta(weeks=1)
    return out


# ---------- data source ----------
def fetch_window(friday, sunday, tier):
    params = {
        "engine": "google_travel_explore",
        "departure_id": CFG["origin"],
        "outbound_date": friday.isoformat(),
        "return_date": sunday.isoformat(),
        "type": 1,
        "stops": CFG["stops"],
        "max_duration": CFG["max_duration_minutes"],
        "travel_mode": 1,
        "include_airlines": ",".join(tier["airlines"]),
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


def demo_window(friday, sunday, tier):
    rnd = random.Random(f"{friday}{tier['label']}")
    lcc = tier["label"] == "LOW-COST"
    spots = {"LAS": 130, "DEN": 140, "MSY": 150, "CUN": 260, "ORD": 160, "MCO": 170,
             "SAN": 190, "LGA": 250, "SEA": 240, "MIA": 200}
    names = {"LAS": "Las Vegas", "DEN": "Denver", "MSY": "New Orleans", "CUN": "Cancun", "ORD": "Chicago",
             "MCO": "Orlando", "SAN": "San Diego", "LGA": "New York", "SEA": "Seattle", "MIA": "Miami"}
    out = []
    for code, base in spots.items():
        price = int(base * (0.55 if lcc else 1.25) * rnd.uniform(0.9, 1.15))
        if rnd.random() < 0.12:
            price = int(price * 0.5)
        out.append({"name": names[code], "country": "United States",
                    "destination_airport": {"code": code}, "start_date": friday.isoformat(),
                    "end_date": sunday.isoformat(), "flight_price": price, "flight_duration": 180,
                    "number_of_stops": 0, "airline": "Frontier" if lcc else "Delta"})
    return out


# ---------- history ----------
def load_hist():
    if HIST_PATH.exists():
        h = json.loads(HIST_PATH.read_text())
    else:
        h = {"obs": {}, "alerted": {}}
    # migrate v1 history (no tier prefix) into the low-cost tier
    h["obs"] = {(k if ":" in k else f"low_cost:{k}"): v for k, v in h["obs"].items()}
    h["alerted"] = {(k if k.count("|") == 2 else f"low_cost|{k}"): v for k, v in h["alerted"].items()}
    return h


def save_hist(h, today):
    cutoff = (today - timedelta(days=CFG["history_days"])).isoformat()
    for k in list(h["obs"]):
        h["obs"][k] = [o for o in h["obs"][k] if o["d"] >= cutoff]
        if not h["obs"][k]:
            del h["obs"][k]
    h["alerted"] = {k: v for k, v in h["alerted"].items() if k.split("|")[-1] >= today.isoformat()}
    HIST_PATH.write_text(json.dumps(h, indent=1))


# ---------- core ----------
def gflights_link(code, start, end):
    return (f"https://www.google.com/travel/flights?q=Flights+from+{CFG['origin']}"
            f"+to+{code}+on+{start}+through+{end}")


def collect(fetch, today):
    best = {}
    for tname, tier in TIERS.items():
        for fri in upcoming_fridays(CFG["max_days_ahead"], today):
            sun = fri + timedelta(days=2)
            try:
                dests = fetch(fri, sun, tier)
            except Exception as e:
                print(f"warn: {tname} {fri} failed: {e}", file=sys.stderr)
                continue
            for d in dests:
                price = d.get("flight_price")
                code = (d.get("destination_airport") or {}).get("code")
                if not price or not code:
                    continue
                start = d.get("start_date", fri.isoformat())
                key = (tname, code, start)
                direct = "location" not in (d.get("destination_airport") or {})
                cur = best.get(key)
                if cur is None or (direct and not cur["direct"]) or price < cur["price"]:
                    best[key] = {"tier": tname, "code": code, "name": d["name"],
                                 "country": d.get("country", ""), "start": start,
                                 "end": d.get("end_date", sun.isoformat()), "price": int(price),
                                 "stops": d.get("number_of_stops"), "airline": d.get("airline", ""),
                                 "direct": direct}
    return list(best.values())


def find_deals(entries, hist, today):
    result = {}
    for tname, tier in TIERS.items():
        deals = []
        for e in (x for x in entries if x["tier"] == tname):
            past = [o["p"] for o in hist["obs"].get(f"{tname}:{e['code']}", []) if o["d"] < today.isoformat()]
            if len(past) >= CFG["baseline_min_samples"]:
                base = statistics.median(past)
                saving = base - e["price"]
                if saving >= tier["min_saving_usd"] and saving / base * 100 >= tier["min_drop_pct"]:
                    e.update(baseline=int(base), saving=int(saving), basis="vs its usual price")
                    deals.append(e)
            elif e["price"] <= tier["cold_start_cap_usd"]:
                e.update(baseline=None, saving=tier["cold_start_cap_usd"] - e["price"],
                         basis="under cold-start cap (still learning this route)")
                deals.append(e)
        fresh = []
        for e in deals:
            prev = hist["alerted"].get(f"{tname}|{e['code']}|{e['start']}")
            if prev is None or e["price"] <= prev * 0.9:
                fresh.append(e)
        fresh.sort(key=lambda x: -x["saving"])
        result[tname] = fresh[: tier["max_alerts"]]
    return result


def record(entries, hist, today):
    for e in entries:
        hist["obs"].setdefault(f"{e['tier']}:{e['code']}", []).append(
            {"d": today.isoformat(), "trip": e["start"], "p": e["price"]})


def fmt_when(e):
    return date.fromisoformat(e["start"]).strftime("%b %-d")


def plain_digest(by_tier):
    sections = []
    for tname, deals in by_tier.items():
        if not deals:
            continue
        lines = [f"== {TIERS[tname]['label']} =="]
        if tname == "low_cost":
            lines.append("(bags usually extra - check total)")
        for e in deals:
            extra = f", usually ~${e['baseline']}" if e["baseline"] else ""
            stops = "nonstop" if e["stops"] == 0 else f"{e['stops']} stop"
            lines.append(f"{e['name']} ({e['code']}) ${e['price']} RT, Fri {fmt_when(e)}-Sun, "
                         f"{stops}, {e['airline']}{extra}\n{gflights_link(e['code'], e['start'], e['end'])}")
        sections.append("\n".join(lines))
    return "\n\n".join(sections)


def claude_digest(by_tier):
    key = os.environ.get("ANTHROPIC_API_KEY")
    if not key:
        return None
    payload = {TIERS[t]["label"]: [{k: e[k] for k in ("name", "code", "country", "start", "end", "price",
                                                      "baseline", "stops", "airline", "basis")} for e in d]
               for t, d in by_tier.items() if d}
    prompt = (
        "You are my flight-deal scout. I live in Dallas (DFW) and want cheap Fri-Sun weekend trips. "
        "Below are new deals in two groups: LOW-COST carriers and FULL-SERVICE carriers (prices are "
        "round-trip USD). Write a tight push-notification digest with one section per group, headed "
        "exactly '== LOW-COST ==' and '== FULL-SERVICE ==' (omit an empty group). Rank best-first within "
        "each. One or two lines per deal: price, dates, and an honest note on whether it is worth it "
        "(season/weather, events only if you are confident, odd timing risk). For low-cost, mention bag "
        "fees once in the section, not per deal. Do not invent facts. Plain text, no markdown, "
        "under 1500 characters, no links.\n\n" + json.dumps(payload))
    try:
        r = requests.post("https://api.anthropic.com/v1/messages",
                          headers={"x-api-key": key, "anthropic-version": "2023-06-01",
                                   "content-type": "application/json"},
                          json={"model": CFG["claude_model"], "max_tokens": 900,
                                "messages": [{"role": "user", "content": prompt}]}, timeout=60)
        r.raise_for_status()
        text = "".join(b.get("text", "") for b in r.json()["content"]).strip()
        seen, links = set(), []
        for d in by_tier.values():
            for e in d:
                if (e["code"], e["start"]) not in seen:
                    seen.add((e["code"], e["start"]))
                    links.append(f"{e['code']} {fmt_when(e)}: {gflights_link(e['code'], e['start'], e['end'])}")
        return text + "\n\nVerify before booking:\n" + "\n".join(links)
    except Exception as ex:
        print(f"warn: Claude digest failed, using plain digest: {ex}", file=sys.stderr)
        return None


def notify(title, body, dry):
    body = body.encode("utf-8")[:3900].decode("utf-8", "ignore")
    topic = os.environ.get("NTFY_TOPIC")
    if dry or not topic:
        print(f"\n=== {title} ===\n{body}\n")
        if not dry:
            print("warn: NTFY_TOPIC not set, nothing pushed", file=sys.stderr)
        return
    requests.post(f"https://ntfy.sh/{topic}", data=body.encode("utf-8"),
                  headers={"Title": title, "Tags": "airplane", "Priority": "high"}, timeout=30
                  ).raise_for_status()


def searches_left():
    try:
        r = requests.get("https://serpapi.com/account.json",
                         params={"api_key": os.environ["SERPAPI_API_KEY"]}, timeout=30)
        j = r.json()
        v = j.get("total_searches_left", j.get("plan_searches_left"))
        return int(v) if v is not None else None
    except Exception:
        return None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--demo", action="store_true", help="fake data, no network/keys, no history writes")
    ap.add_argument("--today", help="override today (YYYY-MM-DD), for testing")
    a = ap.parse_args()
    today = date.fromisoformat(a.today) if a.today else date.today()

    fetch = demo_window if a.demo else fetch_window
    if not a.demo and not os.environ.get("SERPAPI_API_KEY"):
        sys.exit("SERPAPI_API_KEY is not set")

    hist = load_hist()

    if not a.demo:  # quota guard: don't half-scan or silently fail when the plan runs dry
        needed = len(upcoming_fridays(CFG["max_days_ahead"], today)) * len(TIERS)
        left = searches_left()
        if left is not None and left < needed:
            month = today.strftime("%Y-%m")
            print(f"Only {left} SerpApi searches left (need {needed}). Skipping run.")
            if hist.get("quota_warned") != month:
                notify("Fare hunter paused: SerpApi quota used up",
                       f"{left} searches left, each run needs {needed}. Resumes next billing cycle, "
                       "or upgrade your SerpApi plan / run less often.", dry=False)
                hist["quota_warned"] = month
                save_hist(hist, today)
            return

    entries = collect(fetch, today)
    if not entries:
        sys.exit("No results at all this run (API problem?). History left untouched.")
    by_tier = find_deals(entries, hist, today)
    total = sum(len(v) for v in by_tier.values())
    print(f"{len(entries)} fares scanned, {total} new deals "
          f"({', '.join(f'{len(v)} {t}' for t, v in by_tier.items())})")
    if total:
        body = (claude_digest(by_tier) if not a.demo else None) or plain_digest(by_tier)
        counts = " / ".join(f"{len(v)} {TIERS[t]['label'].lower()}" for t, v in by_tier.items() if v)
        notify(f"{total} weekend flight deals from {CFG['origin']} ({counts})", body, dry=a.demo)
        for t, deals in by_tier.items():
            for e in deals:
                hist["alerted"][f"{t}|{e['code']}|{e['start']}"] = e["price"]
    if not a.demo:
        record(entries, hist, today)
        save_hist(hist, today)


if __name__ == "__main__":
    main()
