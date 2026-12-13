# Weekend Fare Hunter (DFW)

Runs daily on GitHub Actions. Scans the next 8 Fri->Sun windows for the cheapest round trips from DFW
to anywhere (Google Travel Explore via SerpApi), learns each destination's normal price, and pushes
a phone alert only when something is genuinely cheap. If you add an Anthropic key, Claude ranks the
deals and writes the digest.

## One-time setup (~10 minutes)
1. **SerpApi key**: sign up at serpapi.com, copy your API key. Check your plan's monthly search limit:
   each run uses `weeks_ahead` searches (8 by default, ~240/month at one run per day). Lower
   `weeks_ahead` in config.json if needed.
2. **Phone alerts**: install the free *ntfy* app, subscribe to a long random topic name
   (e.g. `neeraj-fares-8f3k29xq`). That string is your NTFY_TOPIC.
3. **GitHub**: create a *private* repo, upload this folder's contents, then go to
   Settings -> Secrets and variables -> Actions and add:
   - `SERPAPI_API_KEY`
   - `NTFY_TOPIC`
   - `ANTHROPIC_API_KEY` (optional, enables Claude-written digests)
4. Actions tab -> "Weekend fare hunter" -> **Run workflow** to test. After that it runs by itself daily.

## How "cheap" is decided
- Needs ~8 past observations of a destination before it trusts its own history. Until then
  it alerts on fares under `cold_start_cap_usd` ($100).
- After that: alert when a fare is >= `min_drop_pct` (30%) and >= `min_saving_usd` ($40) below that
  destination's median price.
- Same trip is not re-alerted unless the price drops another 10%.

## Tuning (config.json)
`stops` (0 any, 1 nonstop, 2 <=1 stop, 3 <=2 stops), `max_duration_minutes`, `weeks_ahead`, thresholds.

## Try it locally
`pip install -r requirements.txt && python hunter.py --demo`
